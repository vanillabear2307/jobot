"""AuthAgent: encrypted portal credentials (plus-addressed signup) and read-only IMAP OTP."""

from __future__ import annotations

import base64
import hashlib
import imaplib
import logging
import re
import secrets
import sqlite3
import string
from email import message_from_bytes
from email.utils import parsedate_to_datetime
from typing import Any

from bs4 import BeautifulSoup
from cryptography.fernet import Fernet

from app import db
from app.agents.schemas import ExtAuthOtpResponse, ExtAuthResolveResponse

logger = logging.getLogger("job_automator.auth")

_OTP_RE = re.compile(r"\b(\d{4,8})\b")
_MAGIC_LINK_RE = re.compile(r"https?://[^\s<>\"']+(?:verify|confirm|auth|magic|token|login)[^\s<>\"']*", re.IGNORECASE)


def _derive_fernet(credential_key: str) -> Fernet:
    """Derive a 32-byte urlsafe Fernet key from CREDENTIAL_KEY."""
    if not credential_key.strip():
        raise ValueError("CREDENTIAL_KEY must be configured for portal credential encryption.")
    digest = hashlib.sha256(credential_key.strip().encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_secret(plaintext: str, credential_key: str) -> str:
    """Encrypt a portal password with Fernet."""
    return _derive_fernet(credential_key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str, credential_key: str) -> str:
    """Decrypt a stored portal password with Fernet."""
    return _derive_fernet(credential_key).decrypt(ciphertext.encode("ascii")).decode("utf-8")


def generate_strong_password(length: int = 18) -> str:
    """Generate a strong random password with upper, lower, digits, and symbols."""
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice("!@#$%^&*"),
    ]
    chars.extend(secrets.choice(alphabet) for _ in range(max(4, length - 4)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def make_plus_address(base_email: str, host: str) -> str:
    """Create a distinct plus-addressed email per portal host."""
    local, domain = base_email.strip().split("@", 1)
    base_local = local.split("+", 1)[0]
    slug = re.sub(r"[^a-z0-9]+", "", host.lower())[:20] or "portal"
    return f"{base_local}+{slug}@{domain}"


def resolve_portal_auth(
    conn: sqlite3.Connection,
    *,
    host: str,
    mode: str,
    base_email: str,
    credential_key: str,
    company_slug: str | None = None,
) -> ExtAuthResolveResponse:
    """Return saved {email, password} for host or generate/store a new plus-addressed signup."""
    norm_host = host.strip().lower()
    existing = db.get_portal_credential(conn, norm_host)
    if existing is not None and mode.upper() != "FORCE_SIGNUP":
        pwd = decrypt_secret(str(existing["password_encrypted"]), credential_key)
        return ExtAuthResolveResponse(
            email=str(existing["email"]),
            password=pwd,
            created=False,
        )

    slug_source = company_slug or norm_host
    email = make_plus_address(base_email, slug_source)
    password = generate_strong_password()
    encrypted = encrypt_secret(password, credential_key)
    db.save_portal_credential(conn, norm_host, email, encrypted)
    db.log_event(conn, None, "PORTAL_CREDENTIAL_CREATED", {"host": norm_host, "email": email})
    return ExtAuthResolveResponse(email=email, password=password, created=True)


def _extract_email_text(raw_bytes: bytes) -> tuple[str, str, str, float]:
    """Return (sender, to_addr, plain_text, date_ts) from raw RFC822 bytes."""
    msg = message_from_bytes(raw_bytes)
    sender = str(msg.get("From") or "").lower()
    to_addr = str(msg.get("To") or "").lower()
    date_hdr = msg.get("Date")
    date_ts = 0.0
    if date_hdr:
        try:
            date_ts = parsedate_to_datetime(date_hdr).timestamp()
        except (TypeError, ValueError):
            date_ts = 0.0

    parts_text: list[str] = []
    if msg.is_multipart():
        for part in msg.walk():
            ctype = part.get_content_type()
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    decoded = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    if ctype == "text/html":
                        decoded = BeautifulSoup(decoded, "lxml").get_text(" ", strip=True)
                    parts_text.append(decoded)
    else:
        payload = msg.get_payload(decode=True)
        if payload:
            decoded = payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
            if msg.get_content_type() == "text/html":
                decoded = BeautifulSoup(decoded, "lxml").get_text(" ", strip=True)
            parts_text.append(decoded)

    return sender, to_addr, "\n".join(parts_text), date_ts


def poll_otp_or_magic_link(
    *,
    gmail_address: str,
    gmail_app_password: str,
    host: str,
    target_email: str,
    since_ts: float,
    processed_uids: set[str],
    imap_client: Any | None = None,
) -> ExtAuthOtpResponse:
    """Read-only IMAP poll using BODY.PEEK[] for 4-8 digit OTPs or verification magic links."""
    owns_client = imap_client is None
    if imap_client is None:
        imap_client = imaplib.IMAP4_SSL("imap.gmail.com", 993)
        imap_client.login(gmail_address, gmail_app_password)

    try:
        imap_client.select("INBOX", readonly=True)
        status, data = imap_client.uid("search", None, "ALL")
        if status != "OK" or not data or not data[0]:
            return ExtAuthOtpResponse(found=False)

        uids = data[0].split()[-25:]
        host_token = host.lower().split(":")[0].split(".")[-2] if "." in host else host.lower()
        target_lower = target_email.strip().lower()

        for uid_b in reversed(uids):
            uid = uid_b.decode("ascii", errors="ignore")
            if uid in processed_uids:
                continue

            # Read-only BODY.PEEK[] never marks messages as \Seen
            f_status, msg_data = imap_client.uid("fetch", uid_b, "(BODY.PEEK[])")
            if f_status != "OK" or not msg_data:
                continue

            raw_bytes = b""
            for item in msg_data:
                if isinstance(item, tuple) and len(item) >= 2 and isinstance(item[1], (bytes, bytearray)):
                    raw_bytes = bytes(item[1])
                    break
            if not raw_bytes:
                continue

            sender, to_addr, plain, msg_ts = _extract_email_text(raw_bytes)
            if msg_ts and msg_ts < (since_ts - 15.0):
                continue
            if target_lower and target_lower not in to_addr and host_token not in sender:
                continue

            processed_uids.add(uid)
            link_match = _MAGIC_LINK_RE.search(plain)
            otp_match = _OTP_RE.search(plain)
            if link_match or otp_match:
                return ExtAuthOtpResponse(
                    found=True,
                    otp_code=otp_match.group(1) if otp_match else None,
                    magic_link=link_match.group(0) if link_match else None,
                )
        return ExtAuthOtpResponse(found=False)
    finally:
        if owns_client:
            try:
                imap_client.logout()
            except imaplib.IMAP4.error:
                pass
