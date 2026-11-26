"""Tests for FastAPI security layer, dashboard pages, applied grid API, and formula-safe exports."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app import db
from app.agents.schemas import ApplyMethod, FormState, JobSource, JobStatus
from app.main import create_app


@pytest.fixture()
def secured_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, Path]:
    monkeypatch.setenv("DASHBOARD_TOKEN", "dash-secret-123")
    monkeypatch.setenv("EXTENSION_TOKEN", "ext-secret-456")
    monkeypatch.setenv("EXTENSION_ID", "abcdefghijklmnopabcdefghijklmnop")
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    db_file = tmp_path / "api_test.db"
    app = create_app(db_path=db_file, env_path=env_file, enable_scheduler=False)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield client, db_file


def test_host_header_blocks_dns_rebinding(secured_client: tuple[TestClient, Path]) -> None:
    client, _ = secured_client
    assert client.get("/health").status_code == 200
    bad = client.get("/health", headers={"Host": "evil.attacker.com:8000"})
    assert bad.status_code == 403


def test_ext_route_security_and_pna_preflight(secured_client: tuple[TestClient, Path]) -> None:
    client, _ = secured_client
    ext_origin = "chrome-extension://abcdefghijklmnopabcdefghijklmnop"

    # Preflight PNA
    pre = client.options(
        "/ext/ping",
        headers={
            "Origin": ext_origin,
            "Access-Control-Request-Private-Network": "true",
        },
    )
    assert pre.status_code == 204
    assert pre.headers["Access-Control-Allow-Origin"] == ext_origin
    assert pre.headers["Access-Control-Allow-Private-Network"] == "true"

    # Missing token -> 401
    assert client.get("/ext/ping", headers={"Origin": ext_origin}).status_code == 401
    # Wrong origin -> 403
    assert (
        client.get(
            "/ext/ping",
            headers={"X-Extension-Token": "ext-secret-456", "Origin": "https://evil.com"},
        ).status_code
        == 403
    )
    # Valid -> 200
    ok = client.get(
        "/ext/ping",
        headers={"X-Extension-Token": "ext-secret-456", "Origin": ext_origin},
    )
    assert ok.status_code == 200


def test_dashboard_auth_csrf_and_path_traversal(secured_client: tuple[TestClient, Path]) -> None:
    client, _ = secured_client

    # Unauthenticated API -> 401
    assert client.get("/api/settings").status_code == 401

    # Login sets HttpOnly session cookie
    login = client.post("/login", data={"token": "dash-secret-123"}, follow_redirects=False)
    assert login.status_code == 303
    assert "jobbot_session" in client.cookies

    # Dashboard HTML pages render
    page1 = client.get("/dashboard/progress")
    assert page1.status_code == 200
    assert "Needs attention" in page1.text
    page2 = client.get("/dashboard/emails")
    assert page2.status_code == 200
    assert "Email Approval Queue" in page2.text

    # State-changing API without CSRF -> 403
    assert client.post("/api/automation/pause").status_code == 403

    # Extract CSRF token from rendered meta tag
    marker = 'name="csrf-token" content="'
    csrf = page1.text.split(marker, 1)[1].split('"', 1)[0]

    paused = client.post("/api/automation/pause", headers={"X-CSRF-Token": csrf})
    assert paused.status_code == 200 and paused.json()["paused"] is True

    # Path traversal rejected
    trav = client.get("/evidence/1/..%2F..%2F.env.png")
    assert trav.status_code in (403, 404)


def test_applied_grid_api_and_formula_safe_exports(secured_client: tuple[TestClient, Path]) -> None:
    client, _ = secured_client
    client.post("/login", data={"token": "dash-secret-123"}, follow_redirects=False)
    page = client.get("/dashboard/progress")
    csrf = page.text.split('name="csrf-token" content="', 1)[1].split('"', 1)[0]

    conn = client.app.state.daemon["conn"]  # type: ignore[attr-defined]
    jid = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/export",
        company="=CMD('calc')",
        role_title="Backend Engineer",
        status=JobStatus.APPLIED,
        form_state=FormState.CONFIRMED,
    )
    app_id = db.create_or_update_application(
        conn,
        job_id=jid,
        apply_method=ApplyMethod.GOOGLE_FORM,
        confirmation_evidence="Confirmed",
    )
    client.patch(
        f"/api/applied/{app_id}/notes",
        json={"notes": "+1+1"},
        headers={"X-CSRF-Token": csrf},
    )

    grid = client.get("/api/applied?q=Backend")
    assert grid.status_code == 200
    assert grid.json()["total"] == 1

    csv_resp = client.get("/api/applied/export.csv")
    assert csv_resp.status_code == 200
    assert "'=CMD('calc')" in csv_resp.text
    assert "'+1+1" in csv_resp.text

    xlsx_resp = client.get("/api/applied/export.xlsx")
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.content[:2] == b"PK"


def test_ext_page_decide_and_pending_confirm(secured_client: tuple[TestClient, Path]) -> None:
    client, _ = secured_client
    headers = {
        "Origin": "chrome-extension://abcdefghijklmnopabcdefghijklmnop",
        "X-Extension-Token": "ext-secret-456",
    }

    # Unauthenticated request must fail
    assert client.post("/ext/page/decide", json={"url": "https://example.com"}).status_code == 401

    # Valid request returns structured decision and populates TTL cache
    dec_resp = client.post(
        "/ext/page/decide",
        headers=headers,
        json={
            "url": "https://example.com/apply",
            "page_text": "Apply for Software Engineer",
            "clickables": [{"index": 0, "tag": "button", "text": "Apply Now"}],
        },
    )
    assert dec_resp.status_code == 200
    assert dec_resp.json()["action"] in ("CLICK", "HUMAN_GATE", "NONE")

    # Confirming a PENDING job transitions PENDING -> SUBMITTING -> CONFIRMED cleanly
    conn = client.app.state.daemon["conn"]  # type: ignore[attr-defined]
    jid = db.insert_job(
        conn,
        source=JobSource.ATS_FEED,
        url="https://example.com/jobs/pending-confirm",
        company="Acme",
        role_title="Backend Engineer",
        status=JobStatus.READY,
        form_state=FormState.PENDING,
    )
    conf_resp = client.post(
        "/ext/applications/confirm",
        headers=headers,
        json={
            "job_id": jid,
            "confirmation_evidence": "URL matched: /thanks",
            "answers_snapshot": {"email": "a@example.com"},
        },
    )
    assert conf_resp.status_code == 200
    updated = db.get_job(conn, jid)
    assert updated is not None
    assert updated["form_state"] == FormState.CONFIRMED.value
