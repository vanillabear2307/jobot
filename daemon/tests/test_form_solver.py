"""Tests for FormAgent: answer_cache hit, sensitive & confidence gates, standing_answers."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app import db
from app.agents.form_solver import normalize_field_key, resolve_form_fields
from app.agents.schemas import ExtFieldDescriptor, JobSource, JobStatus


def _write_resume(path: Path, *, standing_work_auth: str = "") -> Path:
    data = {
        "contact": {
            "name": "Aarav Sharma",
            "email": "aarav@example.com",
            "phone": "+919876543210",
            "location": "Bengaluru",
            "linkedin": "https://linkedin.com/in/aarav",
            "github": "https://github.com/aarav",
        },
        "education": [],
        "experience": [],
        "projects": [
            {
                "id": "p1",
                "name": "API Gateway",
                "tech_stack": "Python, FastAPI",
                "tags": ["backend"],
                "bullets": ["Built high-throughput FastAPI gateway."],
            }
        ],
        "default_project_ids": ["p1"],
        "skills": {"Languages": ["Python"]},
        "standing_answers": {
            "work_authorization": standing_work_auth,
            "salary_expectation": "",
        },
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.asyncio
async def test_form_solver_cache_standing_answers_and_gates(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    resume_path = _write_resume(tmp_path / "resume.json", standing_work_auth="Yes, authorized")
    db.set_cached_answer(conn, normalize_field_key("Years of Python experience"), "2")

    jid = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://docs.google.com/forms/d/e/test/viewform",
        company="Acme",
        role_title="Backend Engineer",
        has_jd=False,
        status=JobStatus.READY,
    )

    fields = [
        ExtFieldDescriptor(key="f1", label="Full Name", required=True),
        ExtFieldDescriptor(key="f2", label="Years of Python experience", required=True),
        ExtFieldDescriptor(
            key="f3",
            label="Are you authorized to work in India?",
            field_type="radio",
            required=True,
            options=["Yes, authorized", "No"],
        ),
        ExtFieldDescriptor(key="f4", label="Expected CTC / Salary Expectation", required=True),
        ExtFieldDescriptor(key="f5", label="Why do you want to join Acme?", required=True),
        ExtFieldDescriptor(
            key="f6",
            label="Are you or a family member a government official?",
            field_type="radio",
            required=True,
            options=["Yes", "No"],
        ),
        ExtFieldDescriptor(
            key="f7",
            label="Country of Citizenship",
            field_type="select",
            required=True,
            options=["India", "United States", "Other"],
        ),
    ]

    resp = await resolve_form_fields(
        conn,
        job_id=jid,
        fields=fields,
        master_resume_path=resume_path,
        staging_dir=tmp_path / "staging",
    )

    assert resp.answers["f1"] == "Aarav Sharma"
    assert resp.answers["f2"] == "2"
    assert resp.answers["f3"] == "Yes, authorized"
    # f4 (uncovered sensitive salary), f5 (low-conf), f6 (govt official), f7 (citizenship) must gate
    assert "f4" in resp.gates
    assert "f5" in resp.gates
    assert "f6" in resp.gates
    assert "f7" in resp.gates
    assert "f1" not in resp.gates
    assert "f2" not in resp.gates
    assert "f3" not in resp.gates


@pytest.mark.asyncio
async def test_form_solver_handles_workday_style_combobox_fields(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    resume_path = _write_resume(tmp_path / "resume_wd.json")
    data = json.loads(resume_path.read_text(encoding="utf-8"))
    data["education"] = [{"institution": "IIT Bombay", "degree": "B.Tech CS", "dates": "2021-2025", "gpa": "9.1"}]
    resume_path.write_text(json.dumps(data), encoding="utf-8")

    jid = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://acme.wd5.myworkdayjobs.com/en-US/jobs/1",
        company="Acme",
        role_title="SDE",
        has_jd=False,
        status=JobStatus.READY,
    )
    fields = [
        ExtFieldDescriptor(
            key="hear",
            label="How did you hear about us?",
            field_type="combobox",
            required=True,
            options=["LinkedIn", "Company Website", "Referral"],
        ),
        ExtFieldDescriptor(
            key="uni",
            label="University / School",
            field_type="combobox",
            required=True,
        ),
        ExtFieldDescriptor(
            key="tn",
            label="Join our Talent Network: Tell us more about yourself and we'll keep you up to date regarding upcoming events.",
            field_type="radio",
            required=True,
            options=["Yes", "No thanks, continue to apply"],
        ),
    ]
    resp = await resolve_form_fields(
        conn, job_id=jid, fields=fields, master_resume_path=resume_path, staging_dir=tmp_path / "staging"
    )
    assert resp.answers["hear"] == "Company Website"
    assert resp.answers["uni"] == "IIT Bombay"
    assert resp.answers["tn"] == "No thanks, continue to apply"
    assert resp.gates == []


@pytest.mark.asyncio
async def test_form_solver_ibm_style_name_split_privacy_and_work_exp(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    resume_path = _write_resume(tmp_path / "resume_ibm.json")
    jid = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://careers.ibm.com/job/1",
        company="IBM",
        role_title="SDE",
        has_jd=False,
        status=JobStatus.READY,
    )
    fields = [
        ExtFieldDescriptor(key="fn", label="Legal first name *", required=True),
        ExtFieldDescriptor(key="ln", label="Legal last name *", required=True),
        ExtFieldDescriptor(
            key="pref",
            label="If you have a preferred name that is different from your legal name, please select yes below; otherwise, please select no.",
            field_type="radio",
            required=True,
            options=["Yes", "No"],
        ),
        ExtFieldDescriptor(
            key="priv",
            label="By checking this box, I confirm that I have read and understand IBM Talent Acquisition Privacy Notice.",
            field_type="checkbox",
            required=True,
        ),
        ExtFieldDescriptor(
            key="exp",
            label="Do you have past working experience?",
            field_type="radio",
            required=True,
            options=["Yes", "No"],
        ),
        ExtFieldDescriptor(
            key="res_cn",
            label="Are you a resident of China or South Korea?",
            field_type="radio",
            required=True,
            options=["Yes", "No"],
        ),
    ]
    data = json.loads(resume_path.read_text(encoding="utf-8"))
    data["contact"]["location"] = "Bengaluru, Karnataka, India"
    resume_path.write_text(json.dumps(data), encoding="utf-8")

    resp = await resolve_form_fields(
        conn, job_id=jid, fields=fields, master_resume_path=resume_path, staging_dir=tmp_path / "staging"
    )
    assert resp.answers["fn"] == "Aarav"
    assert resp.answers["ln"] == "Sharma"
    assert resp.answers["pref"] == "No"
    assert resp.answers["priv"] == "I agree"
    assert resp.answers["exp"] == "No"
    assert resp.answers["res_cn"] == "No"
    assert resp.gates == []


@pytest.mark.asyncio
async def test_decide_page_action_empty_and_no_llm() -> None:
    from app.agents.form_solver import decide_page_action

    empty = await decide_page_action(url="https://example.com", page_text="hi", clickables=[])
    assert empty.action == "NONE"

    no_llm = await decide_page_action(
        url="https://example.com",
        page_text="Apply",
        clickables=[{"index": 0, "tag": "button", "text": "Apply"}],
        llm_model=None,
    )
    assert no_llm.action == "NONE"
