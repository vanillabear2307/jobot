"""Tests for ReplyAgent: ACK vs REPLY, manual lock, GHOSTED revert, and BODY.PEEK[]."""

from __future__ import annotations

import sqlite3
from email.message import EmailMessage

import pytest

from app import db
from app.agents.replies import poll_replies
from app.agents.schemas import (
    ApplyMethod,
    EmailKind,
    EmailState,
    JobSource,
    JobStatus,
    ReplySource,
    ReplyStatus,
)
from app.orchestrator import transition_email_state


class _FakeReplyImap:
    def __init__(self, messages: list[tuple[bytes, bytes]]) -> None:
        self._messages = dict(messages)
        self.fetch_queries: list[str] = []

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        return "OK", [b"1"]

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        if command == "search":
            return "OK", [b" ".join(self._messages.keys())]
        if command == "fetch":
            self.fetch_queries.append(str(args[1]))
            uid_b = args[0]
            return "OK", [(b"1 (BODY[] {100})", self._messages[uid_b])]  # type: ignore[index]
        return "NO", []


@pytest.mark.asyncio
async def test_reply_agent_ack_manual_lock_and_ghosted_revert(conn: sqlite3.Connection) -> None:
    # Job 1: GHOSTED application that receives a late INTERVIEW reply
    j1 = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/r1",
        company="GhostCo",
        role_title="SDE",
        recruiter_email="hr@ghostco.com",
        status=JobStatus.APPLIED,
    )
    d1 = db.insert_email_draft(
        conn,
        job_id=j1,
        kind=EmailKind.COLD,
        followup_no=0,
        subject="Application",
        body="Body text long enough to pass validation.",
        attached_pdf=None,
        message_id="<msg-1@gmail.com>",
        send_idempotency_key="k1",
    )
    transition_email_state(conn, d1, EmailState.APPROVED)
    transition_email_state(conn, d1, EmailState.SENDING)
    transition_email_state(conn, d1, EmailState.SENT)
    a1 = db.create_or_update_application(conn, job_id=j1, apply_method=ApplyMethod.COLD_EMAIL)
    conn.execute("UPDATE applications SET reply_status = 'GHOSTED' WHERE id = ?", (a1,))
    conn.commit()

    # Job 2: MANUAL reply_status must never be overwritten
    j2 = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/r2",
        company="ManualCo",
        role_title="Backend",
        recruiter_email="hr@manualco.com",
        status=JobStatus.APPLIED,
    )
    d2 = db.insert_email_draft(
        conn,
        job_id=j2,
        kind=EmailKind.COLD,
        followup_no=0,
        subject="Application",
        body="Body text long enough to pass validation.",
        attached_pdf=None,
        message_id="<msg-2@gmail.com>",
        send_idempotency_key="k2",
    )
    transition_email_state(conn, d2, EmailState.APPROVED)
    transition_email_state(conn, d2, EmailState.SENDING)
    transition_email_state(conn, d2, EmailState.SENT)
    a2 = db.create_or_update_application(conn, job_id=j2, apply_method=ApplyMethod.COLD_EMAIL)
    conn.execute(
        "UPDATE applications SET reply_status = 'OFFER', reply_source = ? WHERE id = ?",
        (ReplySource.MANUAL.value, a2),
    )
    conn.commit()

    m1 = EmailMessage()
    m1["From"] = "hr@ghostco.com"
    m1["Subject"] = "Re: Application"
    m1["In-Reply-To"] = "<msg-1@gmail.com>"
    m1.set_content("Hi, we would like to schedule a technical interview via Calendly.")

    m2 = EmailMessage()
    m2["From"] = "hr@manualco.com"
    m2["Subject"] = "Re: Application"
    m2["In-Reply-To"] = "<msg-2@gmail.com>"
    m2.set_content("Thank you for applying, automated receipt.")

    imap_stub = _FakeReplyImap([(b"10", m1.as_bytes()), (b"11", m2.as_bytes())])
    res = await poll_replies(
        conn,
        gmail_address="bot@gmail.com",
        gmail_app_password="pwd",
        processed_uids=set(),
        imap_client=imap_stub,
    )

    assert imap_stub.fetch_queries == ["(BODY.PEEK[])", "(BODY.PEEK[])"]
    assert res["updated"] == 1

    r1 = conn.execute("SELECT reply_status, reply_snippet FROM applications WHERE id = ?", (a1,)).fetchone()
    assert r1 is not None and r1["reply_status"] == ReplyStatus.INTERVIEW.value
    assert len(r1["reply_snippet"]) <= 200

    r2 = conn.execute("SELECT reply_status FROM applications WHERE id = ?", (a2,)).fetchone()
    assert r2 is not None and r2["reply_status"] == ReplyStatus.OFFER.value
