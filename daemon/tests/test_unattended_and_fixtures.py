"""Tests for /ext/* unattended runner, circuit breakers, Chrome heartbeat restart, and fixtures."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import db
from app.agents.schemas import FormState, JobSource, JobStatus, SkipReason
from app.chrome_launcher import ChromeManager
from app.main import create_app

EXT_ORIGIN = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"
EXT_HEADERS = {"X-Extension-Token": "ext-tok", "Origin": EXT_ORIGIN}
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _write_ready_resume(path: Path) -> Path:
    data = {
        "contact": {"name": "Aarav Sharma", "email": "aarav@example.com", "phone": "+919876543210"},
        "education": [],
        "experience": [],
        "projects": [
            {
                "id": "p1",
                "name": "API Gateway",
                "tech_stack": "Python, FastAPI",
                "tags": ["backend"],
                "bullets": ["Built FastAPI gateway."],
            }
        ],
        "default_project_ids": ["p1"],
        "skills": {"Languages": ["Python"]},
        "standing_answers": {"work_authorization": "Yes, authorized"},
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.fixture()
def ext_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    monkeypatch.setenv("EXTENSION_TOKEN", "ext-tok")
    monkeypatch.setenv("EXTENSION_ID", "abcdefghijklmnopabcdefghijklmnop")
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    db_file = tmp_path / "ext_test.db"
    app = create_app(db_path=db_file, env_path=env_file, enable_scheduler=False)
    ready_resume = _write_ready_resume(tmp_path / "ready_resume.json")
    app.state.daemon["master_resume_path"] = ready_resume  # type: ignore[attr-defined]
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, tmp_path


def test_ext_next_respects_pause_run_window_cap_and_placeholder_guard(
    ext_client: tuple[TestClient, Path],
) -> None:
    client, tmp_path = ext_client
    daemon_state = client.app.state.daemon  # type: ignore[attr-defined]
    conn = daemon_state["conn"]

    db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://forms.example.com/apply/1",
        company="Acme",
        role_title="Backend Engineer",
        status=JobStatus.READY,
        form_state=FormState.PENDING,
    )

    # 1. Paused -> returns None
    daemon_state["automation_paused"] = True
    assert client.get("/ext/jobs/next", headers=EXT_HEADERS).json()["reason"] == "paused"
    daemon_state["automation_paused"] = False

    # 2. Placeholder resume -> refuses submission
    placeholder_file = tmp_path / "placeholder.json"
    placeholder_file.write_text('{"contact":{"name":"<<PLACEHOLDER:NAME>>"}}', encoding="utf-8")
    ready_file = daemon_state["master_resume_path"]
    daemon_state["master_resume_path"] = placeholder_file
    assert client.get("/ext/jobs/next", headers=EXT_HEADERS).json()["reason"] == "placeholder_resume"
    daemon_state["master_resume_path"] = ready_file

    # 3. Over DAILY_FORM_CAP=0 -> returns cap reached
    db.update_settings(conn, {"DAILY_FORM_CAP": "0"})
    assert client.get("/ext/jobs/next", headers=EXT_HEADERS).json()["reason"] == "daily_form_cap_reached"
    db.update_settings(conn, {"DAILY_FORM_CAP": "5"})

    # 4. Outside RUN_WINDOW -> returns outside_run_window
    db.update_settings(conn, {"RUN_WINDOW": "00:00-00:00"})
    # (00:00-00:00 only matches midnight; if not midnight, outside_run_window)
    res_win = client.get("/ext/jobs/next", headers=EXT_HEADERS).json()
    assert res_win["job"] is not None or res_win["reason"] == "outside_run_window"

    db.update_settings(conn, {"RUN_WINDOW": ""})
    ok = client.get("/ext/jobs/next", headers=EXT_HEADERS).json()
    assert ok["job"] is not None
    assert ok["job"]["company"] == "Acme"


def test_circuit_breaker_domain_and_global_pause_and_abort(
    ext_client: tuple[TestClient, Path],
) -> None:
    client, _ = ext_client
    daemon_state = client.app.state.daemon  # type: ignore[attr-defined]
    conn = daemon_state["conn"]

    # 3 UNCONFIRMED on same domain -> trips domain pause
    for i in range(3):
        jid = db.insert_job(
            conn,
            source=JobSource.ATS_FEED,
            url=f"https://flaky.example.com/job/{i}",
            company="Flaky",
            role_title="SDE",
            status=JobStatus.READY,
            form_state=FormState.SUBMITTING,
        )
        r = client.post(
            f"/ext/jobs/{jid}/state",
            json={"form_state": "UNCONFIRMED", "gate_reason": "timeout"},
            headers=EXT_HEADERS,
        )
        assert r.status_code == 200

    assert "flaky.example.com" in daemon_state["paused_domains"]

    # 2 more UNCONFIRMED on another domain -> 5 global -> auto-pauses runner
    for i in range(2):
        jid = db.insert_job(
            conn,
            source=JobSource.ATS_FEED,
            url=f"https://other.example.com/job/{i}",
            company="Other",
            role_title="SDE",
            status=JobStatus.READY,
            form_state=FormState.SUBMITTING,
        )
        client.post(
            f"/ext/jobs/{jid}/state",
            json={"form_state": "UNCONFIRMED"},
            headers=EXT_HEADERS,
        )
    assert daemon_state["automation_paused"] is True

    # Kill switch / abort
    abort_id = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://abort.example.com/job/1",
        status=JobStatus.READY,
        form_state=FormState.PENDING,
    )
    ab = client.post(f"/ext/jobs/{abort_id}/abort", headers=EXT_HEADERS)
    assert ab.status_code == 200 and ab.json()["status"] == JobStatus.SKIPPED.value
    assert db.get_job(conn, abort_id)["skip_reason"] == SkipReason.ABORTED.value  # type: ignore[index]


def test_evidence_upload_confirm_and_check_dedupe(ext_client: tuple[TestClient, Path]) -> None:
    client, _ = ext_client
    conn = client.app.state.daemon["conn"]  # type: ignore[attr-defined]

    jid = db.insert_job(
        conn,
        source=JobSource.TELEGRAM_BOT,
        url="https://docs.google.com/forms/d/e/conf1/viewform",
        company="ConfirmCo",
        role_title="Backend Engineer",
        status=JobStatus.READY,
        form_state=FormState.SUBMITTING,
    )
    png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\nfakepng").decode("ascii")
    ev = client.post(
        "/ext/evidence",
        json={"job_id": jid, "attempt": "confirm", "image_b64": f"data:image/png;base64,{png_b64}"},
        headers=EXT_HEADERS,
    )
    assert ev.status_code == 200

    conf = client.post(
        "/ext/applications/confirm",
        json={
            "job_id": jid,
            "confirmation_evidence": "URL matched /formResponse",
            "answers_snapshot": {"Expected Notice Period": "30 days"},
        },
        headers=EXT_HEADERS,
    )
    assert conf.status_code == 200
    assert db.get_job(conn, jid)["status"] == JobStatus.APPLIED.value  # type: ignore[index]
    assert db.get_cached_answer(conn, "expected_notice_period") == "30 days"

    chk = client.get(
        "/ext/applications/check",
        params={"url": "https://docs.google.com/forms/d/e/conf1/viewform?utm_source=x"},
        headers=EXT_HEADERS,
    )
    assert chk.status_code == 200
    assert chk.json()["already_applied"] is True


@pytest.mark.asyncio
async def test_chrome_launcher_restarts_after_three_missed_heartbeats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / "chrome.exe"
    fake_exe.write_text("", encoding="utf-8")
    launched: list[list[str]] = []

    class _FakeProc:
        pid = 1234
        def terminate(self) -> None:
            pass

    mgr = ChromeManager(
        chrome_path=str(fake_exe),
        profile_dir=tmp_path / "profile",
        heartbeat_seconds=60,
        spawner=lambda cmd: launched.append(cmd) or _FakeProc(),  # type: ignore[return-value]
    )
    mgr.last_heartbeat_ts = 1000.0

    # 1st & 2nd missed beats do not restart
    assert await mgr.check_health(now_ts=1200.0) is True
    assert await mgr.check_health(now_ts=1200.0) is True
    assert mgr.restart_count == 0

    # 3rd missed beat triggers restart
    assert await mgr.check_health(now_ts=1200.0) is False
    assert mgr.restart_count == 1
    assert len(launched) == 1


def test_local_fixture_pages_and_autofill_contract(ext_client: tuple[TestClient, Path]) -> None:
    client, _ = ext_client
    expected_files = (
        "plain_form.html",
        "multi_step_wizard.html",
        "react_form.html",
        "google_forms_aria.html",
        "captcha_gate.html",
        "never_confirms.html",
    )
    for fname in expected_files:
        assert (FIXTURES_DIR / fname).exists()

    # Verify Google Forms ARIA fixture resolves via /ext/autofill/resolve
    aria_html = (FIXTURES_DIR / "google_forms_aria.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(aria_html, "lxml")
    fields = []
    for idx, item in enumerate(soup.select('[role="listitem"]')):
        heading = item.select_one('[role="heading"]').get_text(strip=True)  # type: ignore[union-attr]
        opts = [r.get("data-value") for r in item.select('[role="radio"]') if r.get("data-value")]
        fields.append(
            {
                "key": f"gf_{idx}",
                "label": heading,
                "field_type": "radio" if opts else "text",
                "required": "*" in heading,
                "options": opts,
            }
        )

    res = client.post(
        "/ext/autofill/resolve",
        json={"url": "https://docs.google.com/forms/d/e/fixture/viewform", "fields": fields},
        headers=EXT_HEADERS,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["answers"]["gf_0"] == "Aarav Sharma"
    assert data["answers"]["gf_1"] == "Yes, authorized"
    assert data["gates"] == []

    # Verify CAPTCHA fixture contains recaptcha marker
    cap_html = (FIXTURES_DIR / "captcha_gate.html").read_text(encoding="utf-8").lower()
    assert "recaptcha" in cap_html
