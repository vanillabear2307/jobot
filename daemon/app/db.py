"""SQLite persistence layer, dedupe, settings, follow-up rules, and audit log."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from zoneinfo import ZoneInfo

from app.agents.schemas import (
    ActionType,
    ApplyMethod,
    EmailKind,
    EmailState,
    FormState,
    JobSource,
    JobStatus,
    ReplySource,
    ReplyStatus,
    SkipReason,
)
from app.config import (
    DEFAULT_DB_PATH,
    EDITABLE_SETTING_KEYS,
    SETTING_SPECS,
    validate_setting_value,
    validate_settings_pair_constraints,
)

_UTM_PARAMS = frozenset({"fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source"})

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id TEXT,
    source TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    dedupe_key TEXT NOT NULL,
    company TEXT NOT NULL DEFAULT '',
    role_title TEXT NOT NULL DEFAULT '',
    recruiter_email TEXT,
    action_type TEXT NOT NULL,
    has_jd INTEGER NOT NULL DEFAULT 1,
    role_hint TEXT,
    raw_post_text TEXT NOT NULL DEFAULT '',
    parsed_json TEXT,
    faiss_score REAL,
    staged_pdf_path TEXT,
    status TEXT NOT NULL,
    skip_reason TEXT,
    form_state TEXT NOT NULL DEFAULT 'NA',
    gate_reason TEXT,
    gate_screenshot_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_dedupe_key ON jobs(dedupe_key);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_form_state ON jobs(form_state);

CREATE TABLE IF NOT EXISTS email_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    followup_no INTEGER NOT NULL DEFAULT 0,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    attached_pdf TEXT,
    state TEXT NOT NULL,
    message_id TEXT NOT NULL,
    in_reply_to TEXT,
    send_idempotency_key TEXT NOT NULL UNIQUE,
    queued_at TEXT NOT NULL,
    sent_at TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_email_drafts_job_id ON email_drafts(job_id);
CREATE INDEX IF NOT EXISTS idx_email_drafts_state ON email_drafts(state);

CREATE TABLE IF NOT EXISTS answer_cache (
    normalized_key TEXT PRIMARY KEY,
    answer_value TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'GLOBAL',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS portal_credentials (
    host TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    password_encrypted TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    company TEXT NOT NULL,
    role_title TEXT NOT NULL,
    company_role_hash TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    recruiter_email TEXT,
    apply_method TEXT NOT NULL,
    resume_pdf_path TEXT,
    resume_filename TEXT,
    resume_sha256 TEXT,
    projects_used TEXT NOT NULL DEFAULT '[]',
    answers_snapshot_json TEXT NOT NULL DEFAULT '{}',
    confirmation_evidence TEXT NOT NULL DEFAULT '',
    evidence_screenshot_path TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    notes TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL,
    reply_status TEXT NOT NULL DEFAULT 'NONE',
    reply_source TEXT NOT NULL DEFAULT 'AUTO',
    last_reply_at TEXT,
    reply_snippet TEXT,
    followup_count INTEGER NOT NULL DEFAULT 0,
    last_followup_at TEXT,
    followup_snooze_until TEXT
);

CREATE INDEX IF NOT EXISTS idx_applications_hash ON applications(company_role_hash);
CREATE INDEX IF NOT EXISTS idx_applications_applied_at ON applications(applied_at);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER,
    event_type TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    timestamp TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_job_id ON events(job_id);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def utc_now() -> datetime:
    """Return current timezone-aware UTC datetime."""
    return datetime.now(UTC)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(ts: str) -> datetime:
    """Parse an ISO-8601 timestamp string into a UTC-aware datetime."""
    normalized = ts.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class ThreadSafeConnection(sqlite3.Connection):
    """SQLite connection guarded by an RLock so shared multi-thread use cannot interleave."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._lock = threading.RLock()

    def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
        with self._lock:
            return super().execute(sql, parameters)

    def executemany(self, sql: str, parameters: Any, /) -> sqlite3.Cursor:
        with self._lock:
            return super().executemany(sql, parameters)

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        with self._lock:
            return super().executescript(sql_script)

    def commit(self) -> None:
        with self._lock:
            super().commit()

    def rollback(self) -> None:
        with self._lock:
            super().rollback()


def get_connection(db_path: Path | str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and busy_timeout."""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(path),
        timeout=30.0,
        check_same_thread=False,
        factory=ThreadSafeConnection,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    """Create all tables and indexes if they do not exist."""
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def normalize_text(value: str) -> str:
    """Normalize company/role text for deterministic deduplication."""
    cleaned = re.sub(r"[^a-z0-9\s]", " ", value.lower())
    return re.sub(r"\s+", " ", cleaned).strip()


def compute_dedupe_key(company: str, role_title: str) -> str:
    """Compute SHA-256 hash of normalized company and role title."""
    norm = f"{normalize_text(company)}|{normalize_text(role_title)}"
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()


def canonicalize_url(url: str) -> str:
    """Strip tracking parameters and normalize URL for uniqueness checks."""
    parsed = urlparse(url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") if parsed.path not in ("", "/") else parsed.path
    query_items = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _UTM_PARAMS
    ]
    query = urlencode(sorted(query_items))
    return urlunparse((scheme, netloc, path, "", query, ""))


def sanitize_resume_filename(company: str, role_title: str, job_id: int) -> str:
    """Produce a safe, filesystem-friendly PDF filename."""
    comp_slug = re.sub(r"[^A-Za-z0-9]+", "_", company).strip("_")[:30] or "Company"
    role_slug = re.sub(r"[^A-Za-z0-9]+", "_", role_title).strip("_")[:35] or "Role"
    return f"Resume_{comp_slug}_{role_slug}_job{job_id}.pdf"


def log_event(
    conn: sqlite3.Connection,
    job_id: int | None,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    commit: bool = True,
) -> int:
    """Insert an audit log event into the events table."""
    cur = conn.execute(
        "INSERT INTO events (job_id, event_type, payload, timestamp) VALUES (?, ?, ?, ?)",
        (job_id, event_type, json.dumps(payload or {}, ensure_ascii=False), utc_now_iso()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid or 0)


# ---------------------------------------------------------------------------
# Settings Helpers
# ---------------------------------------------------------------------------


def seed_settings_from_env(conn: sqlite3.Connection, env_config: dict[str, str]) -> None:
    """Seed editable settings from .env defaults on first run without overwriting existing DB rows."""
    now = utc_now_iso()
    for key in EDITABLE_SETTING_KEYS:
        existing = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if existing is None:
            raw = env_config.get(key, SETTING_SPECS[key].default)
            validated = validate_setting_value(key, raw)
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                (key, validated, now),
            )
    conn.commit()


def get_all_settings(conn: sqlite3.Connection) -> dict[str, str]:
    """Return all editable settings from the database, falling back to spec defaults."""
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    result = {k: SETTING_SPECS[k].default for k in EDITABLE_SETTING_KEYS}
    for row in rows:
        if row["key"] in SETTING_SPECS:
            result[row["key"]] = row["value"]
    return result


def get_setting(conn: sqlite3.Connection, key: str) -> str:
    """Return a single setting value from DB (or spec default)."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is not None:
        return str(row["value"])
    if key in SETTING_SPECS:
        return SETTING_SPECS[key].default
    raise KeyError(f"Unknown setting '{key}'")


def update_settings(
    conn: sqlite3.Connection, updates: dict[str, Any]
) -> dict[str, str]:
    """Validate, persist, and audit-log editable settings updates."""
    if not updates:
        return get_all_settings(conn)

    current = get_all_settings(conn)
    validated_updates: dict[str, str] = {}
    for key, raw_val in updates.items():
        validated_updates[key] = validate_setting_value(key, raw_val)

    merged = {**current, **validated_updates}
    validate_settings_pair_constraints(merged)

    now = utc_now_iso()
    changed: dict[str, dict[str, str]] = {}
    for key, new_val in validated_updates.items():
        old_val = current.get(key, "")
        if old_val != new_val:
            changed[key] = {"old": old_val, "new": new_val}
        conn.execute(
            """
            INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, new_val, now),
        )
    if changed:
        log_event(conn, None, "SETTINGS_UPDATED", {"changes": changed}, commit=False)
    conn.commit()
    return get_all_settings(conn)


# ---------------------------------------------------------------------------
# Jobs & Dedupe Helpers
# ---------------------------------------------------------------------------


def check_dedupe(
    conn: sqlite3.Connection,
    canonical_url: str,
    dedupe_key: str,
    window_days: int = 60,
    now_utc: datetime | None = None,
    exclude_job_id: int | None = None,
) -> tuple[bool, str | None]:
    """Check if URL was ever seen or company+role was applied within window_days."""
    if exclude_job_id is not None:
        url_row = conn.execute(
            "SELECT id FROM jobs WHERE canonical_url = ? AND id != ?",
            (canonical_url, exclude_job_id),
        ).fetchone()
    else:
        url_row = conn.execute(
            "SELECT id FROM jobs WHERE canonical_url = ?", (canonical_url,)
        ).fetchone()
    if url_row is not None:
        return True, "DUPLICATE_URL"

    app_url_row = conn.execute(
        "SELECT id FROM applications WHERE canonical_url = ?", (canonical_url,)
    ).fetchone()
    if app_url_row is not None:
        return True, "DUPLICATE_URL"

    now = now_utc or utc_now()
    cutoff = (now - timedelta(days=window_days)).strftime("%Y-%m-%dT%H:%M:%SZ")

    app_hash_row = conn.execute(
        """
        SELECT id, applied_at FROM applications
        WHERE company_role_hash = ? AND applied_at >= ?
        ORDER BY applied_at DESC LIMIT 1
        """,
        (dedupe_key, cutoff),
    ).fetchone()
    if app_hash_row is not None:
        return True, "DUPLICATE_COMPANY_ROLE_WINDOW"

    if exclude_job_id is not None:
        job_hash_row = conn.execute(
            """
            SELECT id, updated_at FROM jobs
            WHERE dedupe_key = ? AND status = ? AND updated_at >= ? AND id != ?
            ORDER BY updated_at DESC LIMIT 1
            """,
            (dedupe_key, JobStatus.APPLIED.value, cutoff, exclude_job_id),
        ).fetchone()
    else:
        job_hash_row = conn.execute(
            """
            SELECT id, updated_at FROM jobs
            WHERE dedupe_key = ? AND status = ? AND updated_at >= ?
            ORDER BY updated_at DESC LIMIT 1
            """,
            (dedupe_key, JobStatus.APPLIED.value, cutoff),
        ).fetchone()
    if job_hash_row is not None:
        return True, "DUPLICATE_COMPANY_ROLE_WINDOW"

    return False, None


def insert_job(
    conn: sqlite3.Connection,
    *,
    source: JobSource,
    url: str,
    company: str = "",
    role_title: str = "",
    action_type: ActionType = ActionType.FORM,
    external_id: str | None = None,
    recruiter_email: str | None = None,
    has_jd: bool = True,
    role_hint: str | None = None,
    raw_post_text: str = "",
    parsed_json: dict[str, Any] | None = None,
    faiss_score: float | None = None,
    status: JobStatus = JobStatus.RAW,
    skip_reason: SkipReason | None = None,
    form_state: FormState | None = None,
) -> int:
    """Insert a new job record and log JOB_CREATED."""
    canon = canonicalize_url(url)
    dedupe_key = compute_dedupe_key(company, role_title)
    now = utc_now_iso()
    if form_state is None:
        form_state = (
            FormState.PENDING
            if action_type in (ActionType.FORM, ActionType.PORTAL_APPLY, ActionType.BOTH)
            else FormState.NA
        )
    cur = conn.execute(
        """
        INSERT INTO jobs (
            external_id, source, canonical_url, dedupe_key, company, role_title,
            recruiter_email, action_type, has_jd, role_hint, raw_post_text, parsed_json,
            faiss_score, staged_pdf_path, status, skip_reason, form_state,
            gate_reason, gate_screenshot_path, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, NULL, ?, ?)
        """,
        (
            external_id,
            source.value,
            canon,
            dedupe_key,
            company,
            role_title,
            recruiter_email,
            action_type.value,
            1 if has_jd else 0,
            role_hint,
            raw_post_text,
            json.dumps(parsed_json, ensure_ascii=False) if parsed_json is not None else None,
            faiss_score,
            status.value,
            skip_reason.value if skip_reason else None,
            form_state.value,
            now,
            now,
        ),
    )
    job_id = int(cur.lastrowid or 0)
    log_event(
        conn,
        job_id,
        "JOB_CREATED",
        {"source": source.value, "status": status.value, "action_type": action_type.value},
        commit=False,
    )
    conn.commit()
    return job_id


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    """Fetch a job row by ID."""
    return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


def update_job_fields(
    conn: sqlite3.Connection, job_id: int, fields: dict[str, Any], *, commit: bool = True
) -> None:
    """Update whitelisted columns on a job row and refresh updated_at."""
    allowed = {
        "company",
        "role_title",
        "dedupe_key",
        "recruiter_email",
        "action_type",
        "has_jd",
        "role_hint",
        "parsed_json",
        "faiss_score",
        "staged_pdf_path",
        "status",
        "skip_reason",
        "form_state",
        "gate_reason",
        "gate_screenshot_path",
    }
    filtered = {k: v for k, v in fields.items() if k in allowed}
    if not filtered:
        return
    filtered["updated_at"] = utc_now_iso()
    assignments = ", ".join(f"{col} = ?" for col in filtered)
    values = list(filtered.values()) + [job_id]
    conn.execute(f"UPDATE jobs SET {assignments} WHERE id = ?", values)
    if commit:
        conn.commit()


# ---------------------------------------------------------------------------
# Email Drafts Helpers
# ---------------------------------------------------------------------------


def has_pending_followup(conn: sqlite3.Connection, job_id: int) -> bool:
    """Return True if there is already a pending follow-up draft for this job."""
    row = conn.execute(
        """
        SELECT id FROM email_drafts
        WHERE job_id = ? AND kind = ? AND state IN (?, ?, ?)
        LIMIT 1
        """,
        (
            job_id,
            EmailKind.FOLLOWUP.value,
            EmailState.AWAITING_APPROVAL.value,
            EmailState.APPROVED.value,
            EmailState.SENDING.value,
        ),
    ).fetchone()
    return row is not None


def insert_email_draft(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    kind: EmailKind,
    followup_no: int,
    subject: str,
    body: str,
    attached_pdf: str | None,
    message_id: str,
    send_idempotency_key: str,
    in_reply_to: str | None = None,
) -> int:
    """Insert a new email draft starting in AWAITING_APPROVAL."""
    if kind == EmailKind.FOLLOWUP and has_pending_followup(conn, job_id):
        raise ValueError(f"Job {job_id} already has a pending follow-up draft.")

    now = utc_now_iso()
    cur = conn.execute(
        """
        INSERT INTO email_drafts (
            job_id, kind, followup_no, subject, body, attached_pdf,
            state, message_id, in_reply_to, send_idempotency_key,
            queued_at, sent_at, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
        """,
        (
            job_id,
            kind.value,
            followup_no,
            subject,
            body,
            attached_pdf,
            EmailState.AWAITING_APPROVAL.value,
            message_id,
            in_reply_to,
            send_idempotency_key,
            now,
        ),
    )
    draft_id = int(cur.lastrowid or 0)
    log_event(
        conn,
        job_id,
        "EMAIL_DRAFT_CREATED",
        {"draft_id": draft_id, "kind": kind.value, "followup_no": followup_no},
        commit=False,
    )
    conn.commit()
    return draft_id


def get_email_draft(conn: sqlite3.Connection, draft_id: int) -> sqlite3.Row | None:
    """Fetch an email draft by ID."""
    return conn.execute("SELECT * FROM email_drafts WHERE id = ?", (draft_id,)).fetchone()


# ---------------------------------------------------------------------------
# Applications & PDF Promotion / Deletion Helpers
# ---------------------------------------------------------------------------


def compute_sha256(file_path: Path) -> str:
    """Compute hex SHA-256 digest of a file."""
    digest = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_or_update_application(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    apply_method: ApplyMethod,
    projects_used: list[str] | None = None,
    answers_snapshot: dict[str, Any] | None = None,
    confirmation_evidence: str = "",
    evidence_screenshot_path: str | None = None,
    staged_pdf_path: Path | str | None = None,
    applied_dir: Path | None = None,
) -> int:
    """Create or update the single applications row for a job, promoting staged PDF atomically."""
    job = get_job(conn, job_id)
    if job is None:
        raise ValueError(f"Job {job_id} not found.")

    existing = conn.execute("SELECT * FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    now = utc_now_iso()

    if existing is None:
        cur = conn.execute(
            """
            INSERT INTO applications (
                job_id, company, role_title, company_role_hash, canonical_url,
                recruiter_email, apply_method, projects_used, answers_snapshot_json,
                confirmation_evidence, evidence_screenshot_path, attempt_count,
                notes, applied_at, reply_status, reply_source, followup_count
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, '', ?, ?, ?, 0)
            """,
            (
                job_id,
                job["company"],
                job["role_title"],
                job["dedupe_key"],
                job["canonical_url"],
                job["recruiter_email"],
                apply_method.value,
                json.dumps(projects_used or []),
                json.dumps(answers_snapshot or {}, ensure_ascii=False),
                confirmation_evidence,
                evidence_screenshot_path,
                now,
                ReplyStatus.NONE.value,
                ReplySource.AUTO.value,
            ),
        )
        app_id = int(cur.lastrowid or 0)
    else:
        app_id = int(existing["id"])
        conn.execute(
            """
            UPDATE applications
            SET attempt_count = attempt_count + 1,
                confirmation_evidence = COALESCE(NULLIF(?, ''), confirmation_evidence),
                evidence_screenshot_path = COALESCE(?, evidence_screenshot_path),
                answers_snapshot_json = CASE WHEN ? != '{}' THEN ? ELSE answers_snapshot_json END
            WHERE id = ?
            """,
            (
                confirmation_evidence,
                evidence_screenshot_path,
                json.dumps(answers_snapshot or {}, ensure_ascii=False),
                json.dumps(answers_snapshot or {}, ensure_ascii=False),
                app_id,
            ),
        )

    if staged_pdf_path is not None and applied_dir is not None:
        src = Path(staged_pdf_path)
        if src.exists():
            applied_dir.mkdir(parents=True, exist_ok=True)
            safe_name = sanitize_resume_filename(job["company"], job["role_title"], job_id)
            dest = applied_dir / safe_name
            shutil.copy2(src, dest)
            sha = compute_sha256(dest)
            conn.execute(
                """
                UPDATE applications
                SET resume_pdf_path = ?, resume_filename = ?, resume_sha256 = ?
                WHERE id = ?
                """,
                (str(dest), safe_name, sha, app_id),
            )
            src.unlink(missing_ok=True)

    log_event(
        conn,
        job_id,
        "APPLICATION_RECORDED",
        {"app_id": app_id, "apply_method": apply_method.value},
        commit=False,
    )
    conn.commit()
    return app_id


def delete_application(conn: sqlite3.Connection, app_id: int) -> bool:
    """Delete an application record and unlink its stored PDF from disk."""
    row = conn.execute("SELECT * FROM applications WHERE id = ?", (app_id,)).fetchone()
    if row is None:
        return False
    pdf_path = row["resume_pdf_path"]
    if pdf_path:
        Path(pdf_path).unlink(missing_ok=True)
    job_id = row["job_id"]
    conn.execute("DELETE FROM applications WHERE id = ?", (app_id,))
    log_event(
        conn,
        job_id,
        "APPLICATION_DELETED",
        {"app_id": app_id, "company": row["company"], "role_title": row["role_title"]},
        commit=False,
    )
    conn.commit()
    return True


# ---------------------------------------------------------------------------
# Follow-up & Ghosted Rule (Single Source of Truth)
# ---------------------------------------------------------------------------


def compute_calendar_days_since(
    start_iso: str, now_utc: datetime, display_tz: ZoneInfo
) -> int:
    """Compute whole calendar days elapsed in display_tz (handles DST cleanly)."""
    start_local = parse_utc_iso(start_iso).astimezone(display_tz).date()
    now_local = now_utc.astimezone(display_tz).date()
    return (now_local - start_local).days


def compute_followup_due(
    *,
    form_state: str,
    cold_email_sent: bool,
    reply_status: str,
    applied_at: str,
    followup_snooze_until: str | None,
    followup_count: int,
    last_followup_at: str | None,
    followup_after_days: int,
    max_followups: int,
    now_utc: datetime | None = None,
    display_tz: ZoneInfo | None = None,
) -> bool:
    """Canonical Section 10 follow-up due rule used by API, dashboard, and digest."""
    now = now_utc or utc_now()
    tz = display_tz or ZoneInfo("Asia/Kolkata")

    channel_eligible = (
        form_state in (FormState.CONFIRMED.value, FormState.SUBMITTED.value)
        or cold_email_sent
    )
    if not channel_eligible:
        return False

    if reply_status not in (ReplyStatus.NONE.value, ReplyStatus.ACK.value):
        return False

    if followup_count >= max_followups:
        return False

    if followup_snooze_until and parse_utc_iso(followup_snooze_until) > now:
        return False

    days_applied = compute_calendar_days_since(applied_at, now, tz)
    if days_applied < followup_after_days:
        return False

    ref_ts = last_followup_at or applied_at
    days_since_ref = compute_calendar_days_since(ref_ts, now, tz)
    return days_since_ref >= followup_after_days


def is_ghost_due(
    *,
    reply_status: str,
    applied_at: str,
    followup_count: int,
    max_followups: int,
    recruiter_email: str | None,
    ghost_after_days: int,
    now_utc: datetime | None = None,
    display_tz: ZoneInfo | None = None,
) -> bool:
    """Return True when an application should transition to GHOSTED."""
    if reply_status not in (ReplyStatus.NONE.value, ReplyStatus.ACK.value):
        return False
    now = now_utc or utc_now()
    tz = display_tz or ZoneInfo("Asia/Kolkata")
    days_applied = compute_calendar_days_since(applied_at, now, tz)
    if days_applied < ghost_after_days:
        return False
    has_email = bool(recruiter_email and recruiter_email.strip())
    return followup_count >= max_followups or not has_email


# ---------------------------------------------------------------------------
# Answer Cache & Portal Credentials Helpers
# ---------------------------------------------------------------------------


def get_cached_answer(conn: sqlite3.Connection, normalized_key: str) -> str | None:
    """Fetch a cached form answer by normalized key."""
    row = conn.execute(
        "SELECT answer_value FROM answer_cache WHERE normalized_key = ?", (normalized_key,)
    ).fetchone()
    return str(row["answer_value"]) if row is not None else None


def set_cached_answer(
    conn: sqlite3.Connection, normalized_key: str, answer_value: str, scope: str = "GLOBAL"
) -> None:
    """Upsert a reusable form answer into answer_cache."""
    conn.execute(
        """
        INSERT INTO answer_cache (normalized_key, answer_value, scope, updated_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(normalized_key) DO UPDATE SET
            answer_value = excluded.answer_value,
            scope = excluded.scope,
            updated_at = excluded.updated_at
        """,
        (normalized_key, answer_value, scope, utc_now_iso()),
    )
    conn.commit()


def save_portal_credential(
    conn: sqlite3.Connection, host: str, email: str, password_encrypted: str
) -> None:
    """Store encrypted portal credentials for a host."""
    conn.execute(
        """
        INSERT INTO portal_credentials (host, email, password_encrypted, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(host) DO UPDATE SET
            email = excluded.email,
            password_encrypted = excluded.password_encrypted
        """,
        (host.lower(), email, password_encrypted, utc_now_iso()),
    )
    conn.commit()


def get_portal_credential(conn: sqlite3.Connection, host: str) -> sqlite3.Row | None:
    """Fetch stored portal credentials for a host."""
    return conn.execute(
        "SELECT * FROM portal_credentials WHERE host = ?", (host.lower(),)
    ).fetchone()
