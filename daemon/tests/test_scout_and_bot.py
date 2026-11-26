"""Tests for ScoutAgent (TheirStack, ATS feeds) and Telegram ingest bot."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from app import db
from app.agents.schemas import ActionType, JobStatus
from app.agents.scout import scout_ats_feeds, scout_theirstack
from app.bot import (
    extract_role_shorthand,
    ingest_post_text,
    is_authorized_chat,
    split_bulk_posts,
)


@pytest.mark.asyncio
async def test_scout_theirstack_respects_daily_cap_and_filters(conn: sqlite3.Connection) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["limit"] == 6
        assert body["job_country_code_or"] == ["IN"]
        return httpx.Response(
            200,
            headers={"X-Credits-Remaining": "194"},
            json={
                "data": [
                    {
                        "id": 101,
                        "job_title": "Software Engineer I",
                        "final_url": "https://careers.example.in/jobs/101?utm_source=ts",
                        "company_object": {"name": "TechIndia"},
                        "description": "Python backend role. Contact hr@techindia.in.",
                    },
                    {
                        "id": 102,
                        "job_title": "Senior Staff Engineer",
                        "final_url": "https://careers.example.in/jobs/102",
                        "company_object": {"name": "TechIndia"},
                        "description": "Senior role.",
                    },
                ]
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res1 = await scout_theirstack(conn, "fake-key", client=client)
        res2 = await scout_theirstack(conn, "fake-key", client=client)

    assert res1["inserted"] == 1
    assert res1["skipped"] == 1
    assert res1["credits_remaining"] == "194"
    assert res2["status"] == "already_ran_today"

    row = conn.execute("SELECT * FROM jobs WHERE external_id = '101'").fetchone()
    assert row is not None
    assert row["status"] == JobStatus.PARSED.value
    assert row["recruiter_email"] == "hr@techindia.in"
    assert row["canonical_url"] == "https://careers.example.in/jobs/101"


@pytest.mark.asyncio
async def test_scout_ats_feeds_greenhouse_lever_ashby(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    targets_file = tmp_path / "ats_targets.json"
    targets_file.write_text(
        json.dumps(
            {
                "greenhouse": [{"company": "GHCo", "slug": "ghco", "enabled": True}],
                "lever": [{"company": "LeverCo", "slug": "leverco", "enabled": True}],
                "ashby": [{"company": "AshbyCo", "slug": "ashbyco", "enabled": True}],
                "role_keywords": ["software engineer", "backend"],
                "negative_title_keywords": ["senior", "staff"],
            }
        ),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "boards-api.greenhouse.io" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 1,
                            "title": "Software Engineer",
                            "absolute_url": "https://boards.greenhouse.io/ghco/jobs/1",
                            "content": "<p>Python role</p>",
                        },
                        {
                            "id": 2,
                            "title": "Senior Software Engineer",
                            "absolute_url": "https://boards.greenhouse.io/ghco/jobs/2",
                            "content": "<p>Senior</p>",
                        },
                    ]
                },
            )
        if "api.lever.co" in url:
            return httpx.Response(
                200,
                json=[
                    {
                        "id": "lv1",
                        "text": "Backend Engineer",
                        "hostedUrl": "https://jobs.lever.co/leverco/lv1",
                        "descriptionPlain": "FastAPI backend",
                    }
                ],
            )
        if "api.ashbyhq.com" in url:
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": "as1",
                            "title": "Software Engineer Intern",
                            "jobUrl": "https://jobs.ashbyhq.com/ashbyco/as1",
                            "descriptionPlain": "Intern role",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        res = await scout_ats_feeds(conn, targets_path=targets_file, client=client)

    assert res["inserted"] == 3
    assert res["skipped"] == 1
    assert res["errors"] == 0


def test_bot_auth_and_bulk_shorthand_ingest(conn: sqlite3.Connection) -> None:
    assert is_authorized_chat(123456, "123456")
    assert not is_authorized_chat(999999, "123456")
    assert not is_authorized_chat(123456, "")

    assert extract_role_shorthand("https://forms.gle/abc sde") == "SDE"
    assert extract_role_shorthand("https://forms.gle/abc\nbe") == "Backend"
    assert extract_role_shorthand("https://forms.gle/abc da") == "Data Analyst"
    assert extract_role_shorthand("https://forms.gle/abc pm") == "Product Manager"

    bulk = (
        "https://forms.gle/form1 sde\n"
        "---\n"
        "Hiring Backend Intern! Email careers@startup.io\n"
        "===\n"
        "https://forms.gle/form1?utm_source=wa sde\n"
    )
    assert len(split_bulk_posts(bulk)) == 3
    outcomes = ingest_post_text(conn, bulk)

    assert outcomes[0]["status"] == "queued"
    assert outcomes[0]["role_hint"] == "SDE"
    assert outcomes[1]["status"] == "queued"
    assert outcomes[2]["status"] == "duplicate"

    email_job = db.get_job(conn, int(outcomes[1]["job_id"]))
    assert email_job is not None
    assert email_job["action_type"] == ActionType.EMAIL.value
    assert email_job["recruiter_email"] == "careers@startup.io"
