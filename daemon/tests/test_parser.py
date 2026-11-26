"""Tests for ParserAgent: URL unshortening, hydration, email filtering, and thin-JD routing."""

from __future__ import annotations

import sqlite3

import httpx
import pytest

from app import db
from app.agents.parser import (
    extract_recruiter_emails,
    is_recruiter_email,
    parse_raw_job,
    unshorten_url,
)
from app.agents.schemas import JobSource, JobStatus, SkipReason


@pytest.mark.asyncio
async def test_unshorten_url_and_strip_utm() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "forms.gle":
            return httpx.Response(
                302,
                headers={
                    "Location": "https://docs.google.com/forms/d/e/1FAIpQLScTest/viewform?utm_source=tg&fbclid=123"
                },
            )
        return httpx.Response(200, text="ok")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await unshorten_url("https://forms.gle/abc123", client=client)

    assert resolved == "https://docs.google.com/forms/d/e/1FAIpQLScTest/viewform"


def test_filter_non_recruiter_emails() -> None:
    assert not is_recruiter_email("noreply@company.com")
    assert not is_recruiter_email("no-reply+jobs@company.com")
    assert not is_recruiter_email("donotreply@ats.io")
    assert not is_recruiter_email("support@company.com")
    assert not is_recruiter_email("info@company.com")
    assert not is_recruiter_email("privacy@company.com")
    assert is_recruiter_email("recruiting@company.com")

    text = "Send CV to noreply@acme.com, info@acme.com, or talent@acme.com for interview."
    assert extract_recruiter_emails(text) == ["talent@acme.com"]


@pytest.mark.asyncio
async def test_google_form_thin_jd_routes_to_needs_role(conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        html = """
        <html>
          <head><title>Apply Now</title></head>
          <body><div role="heading">Name</div><div role="heading">Email</div></body>
        </html>
        """
        return httpx.Response(200, text=html)

    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://docs.google.com/forms/d/e/thin123/viewform",
        raw_post_text="https://docs.google.com/forms/d/e/thin123/viewform",
        status=JobStatus.RAW,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status = await parse_raw_job(conn, job_id, client=client)

    assert status == JobStatus.NEEDS_ROLE
    row = db.get_job(conn, job_id)
    assert row is not None
    assert row["has_jd"] == 0


@pytest.mark.asyncio
async def test_google_form_with_role_hint_skips_needs_role(conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html><head><title>Quick Form</title></head></html>")

    job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://docs.google.com/forms/d/e/hinted123/viewform",
        role_hint="SDE",
        raw_post_text="https://docs.google.com/forms/d/e/hinted123/viewform sde",
        status=JobStatus.RAW,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status = await parse_raw_job(conn, job_id, client=client)

    assert status == JobStatus.PARSED
    row = db.get_job(conn, job_id)
    assert row is not None
    assert row["has_jd"] == 0


@pytest.mark.asyncio
async def test_parse_greenhouse_hydrates_and_detects_duplicate(conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "boards-api.greenhouse.io" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "title": "Backend Engineer",
                    "content": "<p>Build Python and FastAPI microservices at ScaleCo. Apply now.</p>",
                },
            )
        return httpx.Response(404)

    # Existing applied job for dedupe check
    db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://boards.greenhouse.io/scaleco/jobs/100",
        company="Scaleco",
        role_title="Backend Engineer",
        status=JobStatus.APPLIED,
    )

    dup_job_id = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://boards.greenhouse.io/scaleco/jobs/200",
        raw_post_text="https://boards.greenhouse.io/scaleco/jobs/200",
        status=JobStatus.RAW,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        status = await parse_raw_job(conn, dup_job_id, client=client)

    assert status == JobStatus.SKIPPED
    row = db.get_job(conn, dup_job_id)
    assert row is not None
    assert row["skip_reason"] == SkipReason.DUPLICATE.value
