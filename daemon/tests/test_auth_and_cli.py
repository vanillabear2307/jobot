"""Tests for AuthAgent (plus-addressing, read-only IMAP BODY.PEEK) and CLI credential export."""

from __future__ import annotations

import sqlite3
import time
from email.message import EmailMessage
from pathlib import Path

from app import cli
from app.agents.auth import poll_otp_or_magic_link, resolve_portal_auth


class _FakeImap:
    """In-memory IMAP stub verifying readonly=True and BODY.PEEK[] usage."""

    def __init__(self, raw_email: bytes) -> None:
        self._raw = raw_email
        self.readonly_selected = False
        self.fetch_queries: list[str] = []

    def select(self, mailbox: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.readonly_selected = readonly
        return "OK", [b"1"]

    def uid(self, command: str, *args: object) -> tuple[str, list[object]]:
        if command == "search":
            return "OK", [b"42"]
        if command == "fetch":
            query = str(args[1])
            self.fetch_queries.append(query)
            return "OK", [(b"42 (BODY[] {100})", self._raw)]
        return "NO", []


def test_signup_creates_distinct_plus_address_and_cli_round_trip(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    cred_key = "super-secret-credential-key"
    r1 = resolve_portal_auth(
        conn,
        host="jobs.acme.com",
        mode="SIGNUP",
        base_email="jobbot@gmail.com",
        credential_key=cred_key,
    )
    r2 = resolve_portal_auth(
        conn,
        host="careers.beta.io",
        mode="SIGNUP",
        base_email="jobbot@gmail.com",
        credential_key=cred_key,
    )
    assert r1.created is True
    assert r2.created is True
    assert r1.email != r2.email
    assert r1.email.startswith("jobbot+")
    assert len(r1.password) >= 18

    # Second resolve on same host returns saved credential
    r1_again = resolve_portal_auth(
        conn,
        host="jobs.acme.com",
        mode="LOGIN_OR_SIGNUP",
        base_email="jobbot@gmail.com",
        credential_key=cred_key,
    )
    assert r1_again.created is False
    assert r1_again.email == r1.email
    assert r1_again.password == r1.password

    # CLI export/import round-trip
    export_file = tmp_path / "creds.json"
    assert cli.export_credentials(conn, cred_key, export_file) == 2
    conn.execute("DELETE FROM portal_credentials")
    conn.commit()
    assert cli.import_credentials(conn, cred_key, export_file) == 2
    r1_restored = resolve_portal_auth(
        conn,
        host="jobs.acme.com",
        mode="LOGIN_OR_SIGNUP",
        base_email="jobbot@gmail.com",
        credential_key=cred_key,
    )
    assert r1_restored.password == r1.password


def test_otp_reader_uses_readonly_and_body_peek() -> None:
    msg = EmailMessage()
    msg["From"] = "noreply@acme.com"
    msg["To"] = "jobbot+jobsacmecom@gmail.com"
    msg["Subject"] = "Your verification code"
    msg.set_content("Your one-time verification code is 847291. Verify at https://jobs.acme.com/verify?token=xyz")

    imap_stub = _FakeImap(msg.as_bytes())
    processed: set[str] = set()
    res = poll_otp_or_magic_link(
        gmail_address="jobbot@gmail.com",
        gmail_app_password="pwd",
        host="jobs.acme.com",
        target_email="jobbot+jobsacmecom@gmail.com",
        since_ts=time.time() - 5,
        processed_uids=processed,
        imap_client=imap_stub,
    )

    assert imap_stub.readonly_selected is True
    assert imap_stub.fetch_queries == ["(BODY.PEEK[])"]
    assert res.found is True
    assert res.otp_code == "847291"
    assert res.magic_link == "https://jobs.acme.com/verify?token=xyz"
    assert "42" in processed
