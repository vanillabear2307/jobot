"""FastAPI daemon: security layer, APScheduler, dashboard routes, and email/applied APIs."""

from __future__ import annotations

import base64
import csv
import io
import json
import os
import secrets
import sqlite3
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import (
    Depends,
    FastAPI,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from pydantic import BaseModel, Field

from app import bot, db
from app.agents import auth, emailer, form_solver, matcher, parser, replies, scout
from app.agents.schemas import (
    ApplyMethod,
    EmailState,
    ExtAuthOtpRequest,
    ExtAuthResolveRequest,
    ExtAutofillResolveRequest,
    FormState,
    JobSource,
    JobStatus,
    ReplySource,
    ReplyStatus,
    SkipReason,
)
from app.chrome_launcher import ChromeManager
from app.config import (
    BASE_DIR,
    DATA_DIR,
    EVIDENCE_DIR,
    MASTER_RESUME_PATH,
    RESUMES_APPLIED_DIR,
    RESUMES_STAGING_DIR,
    SettingsValidationError,
    configure_logging,
    get_display_timezone,
    load_env_config,
)
from app.orchestrator import (
    IllegalTransitionError,
    PlaceholderResumeError,
    ensure_resume_ready_for_submission,
    reconcile_on_startup,
    transition_email_state,
    transition_form_state,
    transition_job_status,
)

logger = configure_logging()

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
templates.env.autoescape = True

_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost"})


def _sanitize_formula_cell(val: Any) -> str:
    """Prefix cells starting with =, +, -, or @ to prevent CSV/XLSX formula injection."""
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _safe_data_file(base_dir: Path, target_path: Path) -> Path:
    """Resolve target_path and verify it stays strictly inside DATA_DIR and base_dir."""
    data_root = DATA_DIR.resolve()
    base_root = base_dir.resolve()
    resolved = target_path.resolve()
    if not resolved.is_relative_to(data_root) or not resolved.is_relative_to(base_root):
        raise HTTPException(status_code=403, detail="Path traversal rejected.")
    return resolved


def is_within_run_window(run_window: str, now_local: datetime) -> bool:
    """Return True if run_window is empty or now_local falls inside HH:MM-HH:MM."""
    if not run_window.strip() or "-" not in run_window:
        return True
    try:
        start_s, end_s = run_window.strip().split("-", 1)
        sh, sm = (int(x) for x in start_s.split(":"))
        eh, em = (int(x) for x in end_s.split(":"))
    except ValueError:
        return True
    now_mins = now_local.hour * 60 + now_local.minute
    start_mins = sh * 60 + sm
    end_mins = eh * 60 + em
    if start_mins <= end_mins:
        return start_mins <= now_mins <= end_mins
    return now_mins >= start_mins or now_mins <= end_mins


def cleanup_staging_dir(conn: sqlite3.Connection, staging_dir: Path = RESUMES_STAGING_DIR) -> int:
    """Remove orphaned PDFs in staging older than 24h not referenced by any active job."""
    if not staging_dir.exists():
        return 0
    active_rows = conn.execute(
        "SELECT staged_pdf_path FROM jobs WHERE staged_pdf_path IS NOT NULL AND status NOT IN ('APPLIED', 'SKIPPED')"
    ).fetchall()
    active_paths = {str(Path(r["staged_pdf_path"]).resolve()) for r in active_rows if r["staged_pdf_path"]}
    cutoff = time.time() - 86400
    removed = 0
    for pdf in staging_dir.glob("*.pdf"):
        if str(pdf.resolve()) not in active_paths and pdf.stat().st_mtime < cutoff:
            pdf.unlink(missing_ok=True)
            removed += 1
    return removed


def run_ghosted_sweep(conn: sqlite3.Connection, display_tz: ZoneInfo) -> int:
    """Mark eligible applications as GHOSTED per Section 10 rule."""
    ghost_after = int(db.get_setting(conn, "GHOST_AFTER_DAYS"))
    max_followups = int(db.get_setting(conn, "MAX_FOLLOWUPS"))
    rows = conn.execute(
        "SELECT id, job_id, reply_status, applied_at, followup_count, recruiter_email FROM applications WHERE reply_status IN ('NONE', 'ACK')"
    ).fetchall()
    updated = 0
    for r in rows:
        if db.is_ghost_due(
            reply_status=str(r["reply_status"]),
            applied_at=str(r["applied_at"]),
            followup_count=int(r["followup_count"]),
            max_followups=max_followups,
            recruiter_email=r["recruiter_email"],
            ghost_after_days=ghost_after,
            display_tz=display_tz,
        ):
            conn.execute(
                "UPDATE applications SET reply_status = ?, reply_source = ? WHERE id = ?",
                (ReplyStatus.GHOSTED.value, ReplySource.AUTO.value, int(r["id"])),
            )
            db.log_event(conn, int(r["job_id"]), "APPLICATION_GHOSTED", {"app_id": int(r["id"])}, commit=False)
            updated += 1
    if updated:
        conn.commit()
    return updated


async def run_followup_digest(conn: sqlite3.Connection, env_config: dict[str, str]) -> int:
    """Auto-draft eligible follow-ups (entering AWAITING_APPROVAL) and send Telegram digest."""
    display_tz = get_display_timezone(env_config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"))
    due_rows = _query_applied_rows(conn, display_tz=display_tz, followup_due_only=True)
    for item in due_rows:
        if item["recruiter_email"] and not item["has_pending_followup"]:
            try:
                emailer.draft_followup_email(conn, int(item["id"]))
            except ValueError:
                pass
    if not due_rows:
        return 0
    lines = [f"Follow-ups due today ({len(due_rows)}):"]
    for item in due_rows[:10]:
        lines.append(f"- {item['company']} | {item['role_title']} ({item['days_since']}d)")
    await bot.send_notification(
        os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        os.environ.get("TELEGRAM_OWNER_ID", ""),
        "\n".join(lines),
    )
    return len(due_rows)


# ---------------------------------------------------------------------------
# Request Bodies
# ---------------------------------------------------------------------------


class EmailEditBody(BaseModel):
    subject: str | None = Field(default=None, min_length=3, max_length=160)
    body: str | None = Field(default=None, min_length=10, max_length=3000)


class EmailBatchBody(BaseModel):
    draft_ids: list[int] = Field(default_factory=list)


class NotesPatchBody(BaseModel):
    notes: str = Field(max_length=2000)


class ReplyPatchBody(BaseModel):
    reply_status: ReplyStatus
    reply_snippet: str | None = Field(default=None, max_length=200)


class SnoozeBody(BaseModel):
    days: int = Field(ge=1, le=90)


# ---------------------------------------------------------------------------
# Query Helpers
# ---------------------------------------------------------------------------


def _count_forms_today(conn: sqlite3.Connection, display_tz: ZoneInfo) -> int:
    today_local = db.utc_now().astimezone(display_tz).date()
    rows = conn.execute(
        "SELECT applied_at FROM applications WHERE apply_method != 'COLD_EMAIL'"
    ).fetchall()
    return sum(
        1
        for r in rows
        if db.parse_utc_iso(str(r["applied_at"])).astimezone(display_tz).date() == today_local
    )


def _query_applied_rows(
    conn: sqlite3.Connection,
    *,
    display_tz: ZoneInfo,
    sort: str = "applied_at",
    direction: str = "desc",
    status: str = "",
    apply_type: str = "",
    source: str = "",
    q: str = "",
    date_from: str = "",
    date_to: str = "",
    reply: str = "",
    followup_due_only: bool = False,
) -> list[dict[str, Any]]:
    """Query applications joined with jobs & cold email status, computing followup_due."""
    followup_after = int(db.get_setting(conn, "FOLLOWUP_AFTER_DAYS"))
    max_followups = int(db.get_setting(conn, "MAX_FOLLOWUPS"))
    now_utc = db.utc_now()

    rows = conn.execute(
        """
        SELECT a.*, j.source, j.action_type, j.faiss_score, j.form_state,
               (SELECT state FROM email_drafts d
                WHERE d.job_id = a.job_id AND d.kind = 'COLD'
                ORDER BY d.id DESC LIMIT 1) AS cold_email_state
        FROM applications a
        JOIN jobs j ON j.id = a.job_id
        """
    ).fetchall()

    items: list[dict[str, Any]] = []
    for r in rows:
        cold_sent = r["cold_email_state"] == EmailState.SENT.value
        due = db.compute_followup_due(
            form_state=str(r["form_state"]),
            cold_email_sent=cold_sent,
            reply_status=str(r["reply_status"]),
            applied_at=str(r["applied_at"]),
            followup_snooze_until=r["followup_snooze_until"],
            followup_count=int(r["followup_count"]),
            last_followup_at=r["last_followup_at"],
            followup_after_days=followup_after,
            max_followups=max_followups,
            now_utc=now_utc,
            display_tz=display_tz,
        )
        days_since = db.compute_calendar_days_since(str(r["applied_at"]), now_utc, display_tz)
        eff_status = (
            "SENT"
            if r["apply_method"] == "COLD_EMAIL" and cold_sent
            else str(r["form_state"])
        )
        item = {
            "id": int(r["id"]),
            "job_id": int(r["job_id"]),
            "applied_at": str(r["applied_at"]),
            "company": str(r["company"]),
            "role_title": str(r["role_title"]),
            "source": str(r["source"]),
            "action_type": str(r["action_type"]),
            "apply_method": str(r["apply_method"]),
            "status": eff_status,
            "form_state": str(r["form_state"]),
            "days_since": days_since,
            "reply_status": str(r["reply_status"]),
            "reply_source": str(r["reply_source"]),
            "reply_snippet": r["reply_snippet"] or "",
            "followup_due": due,
            "followup_count": int(r["followup_count"]),
            "followup_snooze_until": r["followup_snooze_until"],
            "has_pending_followup": db.has_pending_followup(conn, int(r["job_id"])),
            "faiss_score": r["faiss_score"],
            "resume_filename": r["resume_filename"],
            "resume_pdf_path": r["resume_pdf_path"],
            "projects_used": json.loads(r["projects_used"] or "[]"),
            "recruiter_email": r["recruiter_email"] or "",
            "canonical_url": str(r["canonical_url"]),
            "confirmation_evidence": str(r["confirmation_evidence"] or ""),
            "evidence_screenshot_path": r["evidence_screenshot_path"],
            "notes": str(r["notes"] or ""),
        }

        if status and item["status"].upper() != status.upper():
            continue
        if apply_type and item["action_type"].upper() != apply_type.upper():
            continue
        if source and item["source"].upper() != source.upper():
            continue
        if reply and item["reply_status"].upper() != reply.upper():
            continue
        if followup_due_only and not due:
            continue
        if date_from and item["applied_at"][:10] < date_from:
            continue
        if date_to and item["applied_at"][:10] > date_to:
            continue
        if q:
            needle = q.lower()
            hay = f"{item['company']} {item['role_title']} {item['notes']} {item['recruiter_email']}".lower()
            if needle not in hay:
                continue
        items.append(item)

    sort_key_map = {
        "applied_at": lambda x: x["applied_at"],
        "company": lambda x: x["company"].lower(),
        "role_title": lambda x: x["role_title"].lower(),
        "days_since": lambda x: x["days_since"],
        "faiss_score": lambda x: x["faiss_score"] if x["faiss_score"] is not None else -1.0,
        "status": lambda x: x["status"],
        "reply_status": lambda x: x["reply_status"],
    }
    key_fn = sort_key_map.get(sort, sort_key_map["applied_at"])
    items.sort(key=key_fn, reverse=(direction.lower() != "asc"))
    return items


# ---------------------------------------------------------------------------
# App Factory
# ---------------------------------------------------------------------------


def create_app(
    *,
    db_path: Path | None = None,
    env_path: Path | None = None,
    enable_scheduler: bool = True,
) -> FastAPI:
    """Create and configure the FastAPI daemon application."""
    env_config = load_env_config(env_path)
    active_db_path = db_path or (BASE_DIR / "data" / "jobs.db")
    conn = db.get_connection(active_db_path)
    db.init_db(conn)
    db.seed_settings_from_env(conn, env_config)

    display_tz = get_display_timezone(env_config.get("DISPLAY_TIMEZONE", "Asia/Kolkata"))
    scheduler = AsyncIOScheduler(timezone=display_tz)

    state: dict[str, Any] = {
        "conn": conn,
        "env_config": env_config,
        "display_tz": display_tz,
        "scheduler": scheduler,
        "sessions": {},  # session_id -> csrf_token
        "automation_paused": False,
        "paused_domains": {},  # domain -> pause_until_iso
        "domain_fail_streaks": {},  # domain -> consecutive non-confirmed count
        "global_fail_streak": 0,
        "last_form_dispatch_ts": 0.0,
        "processed_reply_uids": set(),
        "processed_otp_uids": set(),
        "master_resume_path": MASTER_RESUME_PATH,
        "chrome_manager": ChromeManager(
            chrome_path=env_config.get("CHROME_PATH", ""),
            heartbeat_seconds=int(env_config.get("EXTENSION_HEARTBEAT_SECONDS", "60") or 60),
        ),
    }

    def _reschedule_scout_jobs() -> None:
        if not enable_scheduler:
            return
        for job in list(scheduler.get_jobs()):
            if job.id.startswith("scout_"):
                job.remove()
        scout_times = db.get_setting(conn, "SCOUT_TIMES").strip()
        if not scout_times:
            return
        for idx, hhmm in enumerate(scout_times.split(",")):
            hhmm = hhmm.strip()
            if ":" not in hhmm:
                continue
            h, m = hhmm.split(":", 1)
            scheduler.add_job(
                scout.run_scout,
                CronTrigger(hour=int(h), minute=int(m), timezone=display_tz),
                args=[conn, env_config],
                id=f"scout_{idx}_{hhmm}",
                replace_existing=True,
            )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        reconcile_on_startup(conn)
        tg_app = None
        if enable_scheduler:
            _reschedule_scout_jobs()
            scheduler.add_job(cleanup_staging_dir, "interval", hours=1, args=[conn], id="staging_cleanup", replace_existing=True)
            scheduler.add_job(run_ghosted_sweep, CronTrigger(hour=2, minute=0, timezone=display_tz), args=[conn, display_tz], id="ghosted_sweep", replace_existing=True)
            digest_hhmm = db.get_setting(conn, "FOLLOWUP_DIGEST_TIME")
            dh, dm = (int(x) for x in digest_hhmm.split(":"))
            scheduler.add_job(run_followup_digest, CronTrigger(hour=dh, minute=dm, timezone=display_tz), args=[conn, env_config], id="followup_digest", replace_existing=True)
            reply_mins = int(db.get_setting(conn, "REPLY_POLL_MINUTES"))
            scheduler.add_job(
                replies.poll_replies,
                "interval",
                minutes=reply_mins,
                kwargs={
                    "conn": conn,
                    "gmail_address": os.environ.get("GMAIL_ADDRESS", "") or env_config.get("GMAIL_ADDRESS", ""),
                    "gmail_app_password": os.environ.get("GMAIL_APP_PASSWORD", "") or env_config.get("GMAIL_APP_PASSWORD", ""),
                    "processed_uids": state["processed_reply_uids"],
                    "llm_model": env_config.get("LLM_MODEL"),
                },
                id="reply_poll",
                replace_existing=True,
            )
            scheduler.start()

            tg_token = (os.environ.get("TELEGRAM_BOT_TOKEN", "") or env_config.get("TELEGRAM_BOT_TOKEN", "")).strip()
            tg_owner = (os.environ.get("TELEGRAM_OWNER_ID", "") or env_config.get("TELEGRAM_OWNER_ID", "")).strip()
            if tg_token and tg_owner:
                async def _on_tg_ingest(job_ids: list[int]) -> None:
                    for jid in job_ids:
                        try:
                            st = await parser.parse_raw_job(conn, jid, llm_model=env_config.get("LLM_MODEL"))
                            if st == JobStatus.PARSED:
                                st = matcher.score_job(conn, jid, master_resume_path=Path(state["master_resume_path"]))
                            if st == JobStatus.MATCHED:
                                transition_job_status(conn, jid, JobStatus.READY)
                        except Exception as exc:  # noqa: BLE001
                            logger.warning("Auto-pipeline failed for job %d: %s", jid, exc)

                tg_app = bot.build_telegram_application(conn, tg_token, tg_owner, on_ingest=_on_tg_ingest)
                await tg_app.initialize()
                await tg_app.start()
                if tg_app.updater is not None:
                    await tg_app.updater.start_polling(drop_pending_updates=False)
                logger.info("Telegram bot polling started.")
        try:
            yield
        finally:
            if tg_app is not None:
                if tg_app.updater is not None:
                    await tg_app.updater.stop()
                await tg_app.stop()
                await tg_app.shutdown()
            if enable_scheduler and scheduler.running:
                scheduler.shutdown(wait=False)
            conn.close()

    app = FastAPI(title="Job Application Automator", lifespan=lifespan)
    app.state.daemon = state
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # ------------------------------------------------------------------
    # Middleware: Host Validation (DNS Rebinding) & /ext/* PNA Preflight
    # ------------------------------------------------------------------

    @app.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Response:
        host_header = (request.headers.get("host") or "").split(":", 1)[0].strip().lower()
        if host_header and host_header not in _ALLOWED_HOSTS:
            return JSONResponse({"detail": "Invalid Host header."}, status_code=403)

        if request.url.path.startswith("/ext/") and request.method == "OPTIONS":
            ext_id = env_config.get("EXTENSION_ID", "").strip() or os.environ.get("EXTENSION_ID", "").strip()
            origin = request.headers.get("origin", "")
            headers: dict[str, str] = {
                "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                "Access-Control-Allow-Headers": "Content-Type, X-Extension-Token",
                "Vary": "Origin",
            }
            if ext_id:
                expected_origin = f"chrome-extension://{ext_id}"
                if origin != expected_origin:
                    return JSONResponse({"detail": "Origin not allowed."}, status_code=403)
                headers["Access-Control-Allow-Origin"] = expected_origin
            elif origin.startswith("chrome-extension://"):
                headers["Access-Control-Allow-Origin"] = origin

            if request.headers.get("access-control-request-private-network", "").lower() == "true":
                headers["Access-Control-Allow-Private-Network"] = "true"
            return Response(status_code=204, headers=headers)

        response: Response = await call_next(request)
        if request.url.path.startswith("/ext/"):
            ext_id = env_config.get("EXTENSION_ID", "").strip() or os.environ.get("EXTENSION_ID", "").strip()
            origin = request.headers.get("origin", "")
            if ext_id and origin == f"chrome-extension://{ext_id}" or not ext_id and origin.startswith("chrome-extension://"):
                response.headers["Access-Control-Allow-Origin"] = origin
                response.headers["Vary"] = "Origin"
        return response

    # ------------------------------------------------------------------
    # Auth Dependencies
    # ------------------------------------------------------------------

    def _require_dashboard_session(request: Request, is_html: bool = False) -> str:
        dash_token = os.environ.get("DASHBOARD_TOKEN", "").strip() or env_config.get("DASHBOARD_TOKEN", "").strip()
        if not dash_token:
            # Local dev convenience only when DASHBOARD_TOKEN is not configured
            sid = request.cookies.get("jobbot_session") or "dev"
            if sid not in state["sessions"]:
                state["sessions"][sid] = secrets.token_urlsafe(24)
            return state["sessions"][sid]

        sid = request.cookies.get("jobbot_session", "")
        if sid and sid in state["sessions"]:
            return state["sessions"][sid]
        if is_html:
            raise HTTPException(status_code=307, headers={"Location": "/login"})
        raise HTTPException(status_code=401, detail="Dashboard authentication required.")

    def require_api_auth(
        request: Request,
        x_csrf_token: str | None = Header(default=None),
    ) -> None:
        csrf_expected = _require_dashboard_session(request, is_html=False)
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and (
            not x_csrf_token or not secrets.compare_digest(x_csrf_token, csrf_expected)
        ):
            raise HTTPException(status_code=403, detail="Invalid or missing CSRF token.")

    def require_ext_auth(
        request: Request,
        x_extension_token: str | None = Header(default=None),
    ) -> None:
        expected_tok = os.environ.get("EXTENSION_TOKEN", "").strip() or env_config.get("EXTENSION_TOKEN", "").strip()
        if expected_tok and (not x_extension_token or not secrets.compare_digest(x_extension_token, expected_tok)):
            raise HTTPException(status_code=401, detail="Invalid extension token.")

        ext_id = env_config.get("EXTENSION_ID", "").strip() or os.environ.get("EXTENSION_ID", "").strip()
        origin = request.headers.get("origin", "")
        if ext_id and origin and origin != f"chrome-extension://{ext_id}":
            raise HTTPException(status_code=403, detail="Invalid extension origin.")

    # ------------------------------------------------------------------
    # Health & Login
    # ------------------------------------------------------------------

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "login.html", {"error": ""})

    @app.post("/login")
    def login_submit(request: Request, token: str = Form(...)) -> Response:
        dash_token = os.environ.get("DASHBOARD_TOKEN", "").strip() or env_config.get("DASHBOARD_TOKEN", "").strip()
        if dash_token and not secrets.compare_digest(token.strip(), dash_token):
            return templates.TemplateResponse(
                request, "login.html", {"error": "Invalid dashboard token."}, status_code=401
            )
        sid = secrets.token_urlsafe(24)
        csrf = secrets.token_urlsafe(24)
        state["sessions"][sid] = csrf
        resp = RedirectResponse(url="/dashboard/progress", status_code=303)
        resp.set_cookie(
            key="jobbot_session",
            value=sid,
            httponly=True,
            samesite="strict",
            path="/",
        )
        return resp

    # ------------------------------------------------------------------
    # Dashboard Pages (exactly two pages)
    # ------------------------------------------------------------------

    @app.get("/dashboard/progress", response_class=HTMLResponse)
    def dashboard_progress(request: Request) -> HTMLResponse:
        csrf = _require_dashboard_session(request, is_html=True)
        return templates.TemplateResponse(
            request,
            "progress.html",
            {"active_page": "progress", "csrf_token": csrf},
        )

    @app.get("/dashboard/emails", response_class=HTMLResponse)
    def dashboard_emails(request: Request) -> HTMLResponse:
        csrf = _require_dashboard_session(request, is_html=True)
        return templates.TemplateResponse(
            request,
            "emails.html",
            {"active_page": "emails", "csrf_token": csrf},
        )

    # ------------------------------------------------------------------
    # Extension Runner & Evidence APIs (/ext/*)
    # ------------------------------------------------------------------

    def _is_domain_paused(domain: str) -> bool:
        until_iso = state["paused_domains"].get(domain)
        if not until_iso:
            return False
        if db.parse_utc_iso(until_iso) <= db.utc_now():
            del state["paused_domains"][domain]
            return False
        return True

    def _count_domain_forms_today(domain: str) -> int:
        today_local = db.utc_now().astimezone(display_tz).date()
        rows = conn.execute(
            "SELECT canonical_url, applied_at FROM applications WHERE apply_method != 'COLD_EMAIL'"
        ).fetchall()
        cnt = 0
        for r in rows:
            if (
                urlparse(str(r["canonical_url"])).netloc.lower() == domain
                and db.parse_utc_iso(str(r["applied_at"])).astimezone(display_tz).date() == today_local
            ):
                cnt += 1
        return cnt

    @app.get("/ext/ping", dependencies=[Depends(require_ext_auth)])
    def ext_ping() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/ext/heartbeat", dependencies=[Depends(require_ext_auth)])
    def ext_heartbeat() -> dict[str, Any]:
        state["chrome_manager"].record_heartbeat()
        return {"ok": True, "paused": state["automation_paused"]}

    @app.get("/ext/jobs/queue", dependencies=[Depends(require_ext_auth)])
    def ext_jobs_queue() -> dict[str, Any]:
        rows = conn.execute(
            """
            SELECT id, company, role_title, canonical_url, action_type, status, form_state, role_hint, gate_reason
            FROM jobs
            WHERE status IN ('READY', 'NEEDS_ROLE') OR form_state IN ('HUMAN_GATE', 'UNCONFIRMED')
            ORDER BY id ASC LIMIT 50
            """
        ).fetchall()
        return {"jobs": [dict(r) for r in rows]}

    @app.get("/ext/jobs/next", dependencies=[Depends(require_ext_auth)])
    def ext_jobs_next() -> dict[str, Any]:
        if state["automation_paused"]:
            return {"job": None, "reason": "paused"}

        run_window = db.get_setting(conn, "RUN_WINDOW")
        if not is_within_run_window(run_window, datetime.now(display_tz)):
            return {"job": None, "reason": "outside_run_window"}

        try:
            ensure_resume_ready_for_submission(Path(state["master_resume_path"]))
        except PlaceholderResumeError:
            return {"job": None, "reason": "placeholder_resume"}

        daily_cap = int(db.get_setting(conn, "DAILY_FORM_CAP"))
        if _count_forms_today(conn, display_tz) >= daily_cap:
            return {"job": None, "reason": "daily_form_cap_reached"}

        delay_min = int(db.get_setting(conn, "APPLY_DELAY_MIN"))
        if state["last_form_dispatch_ts"] > 0 and (time.time() - state["last_form_dispatch_ts"]) < delay_min:
            return {"job": None, "reason": "apply_delay_active"}

        per_domain_cap = int(db.get_setting(conn, "PER_DOMAIN_DAILY_CAP"))
        candidates = conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'READY' AND form_state = 'PENDING'
            ORDER BY id ASC LIMIT 25
            """
        ).fetchall()

        for row in candidates:
            domain = urlparse(str(row["canonical_url"])).netloc.lower()
            if _is_domain_paused(domain):
                continue
            if _count_domain_forms_today(domain) >= per_domain_cap:
                continue
            state["last_form_dispatch_ts"] = time.time()
            return {
                "job": {
                    "id": int(row["id"]),
                    "canonical_url": str(row["canonical_url"]),
                    "company": str(row["company"]),
                    "role_title": str(row["role_title"]),
                    "action_type": str(row["action_type"]),
                    "role_hint": row["role_hint"],
                    "auto_submit_forms": db.get_setting(conn, "AUTO_SUBMIT_FORMS") == "true",
                    "unattended_forms": db.get_setting(conn, "UNATTENDED_FORMS") == "true",
                    "min_form_confidence": float(db.get_setting(conn, "MIN_FORM_CONFIDENCE")),
                },
                "reason": None,
            }
        return {"job": None, "reason": "no_eligible_jobs"}

    @app.post("/ext/autofill/resolve", dependencies=[Depends(require_ext_auth)])
    async def ext_autofill_resolve(payload: ExtAutofillResolveRequest) -> dict[str, Any]:
        job_id = payload.job_id
        if job_id is None:
            canon = db.canonicalize_url(payload.url)
            existing = conn.execute("SELECT id FROM jobs WHERE canonical_url = ?", (canon,)).fetchone()
            if existing is not None:
                job_id = int(existing["id"])
            else:
                job_id = db.insert_job(
                    conn,
                    source=JobSource.TELEGRAM_BOT,
                    url=canon,
                    role_hint=payload.role_hint,
                    has_jd=False,
                    status=JobStatus.READY,
                )
        resp = await form_solver.resolve_form_fields(
            conn,
            job_id=job_id,
            fields=payload.fields,
            role_hint=payload.role_hint,
            master_resume_path=Path(state["master_resume_path"]),
            llm_model=env_config.get("LLM_MODEL"),
        )
        return resp.model_dump()

    @app.post("/ext/page/decide", dependencies=[Depends(require_ext_auth)])
    async def ext_page_decide(body: dict[str, Any]) -> dict[str, Any]:
        import hashlib

        url = str(body.get("url") or "")
        page_text = str(body.get("page_text") or "")
        clickables = list(body.get("clickables") or [])
        cache_key = (
            url,
            hashlib.sha256(page_text[:500].encode("utf-8", errors="ignore")).hexdigest()[:16],
            len(clickables),
        )
        decide_cache: dict[tuple[str, str, int], tuple[float, dict[str, Any]]] = state.setdefault(
            "page_decide_cache", {}
        )
        now_ts = time.time()
        cached = decide_cache.get(cache_key)
        if cached and (now_ts - cached[0]) < 30.0:
            return cached[1]
        decision = await form_solver.decide_page_action(
            url=url,
            page_text=page_text,
            clickables=clickables,
            llm_model=env_config.get("LLM_MODEL"),
        )
        result = decision.model_dump()
        decide_cache[cache_key] = (now_ts, result)
        return result

    @app.post("/ext/auth/resolve", dependencies=[Depends(require_ext_auth)])
    def ext_auth_resolve(payload: ExtAuthResolveRequest) -> dict[str, Any]:
        base_email = os.environ.get("GMAIL_ADDRESS", "") or env_config.get("GMAIL_ADDRESS", "") or "jobbot@gmail.com"
        cred_key = os.environ.get("CREDENTIAL_KEY", "") or env_config.get("CREDENTIAL_KEY", "") or "local-dev-key"
        resp = auth.resolve_portal_auth(
            conn,
            host=payload.host,
            mode=payload.mode,
            base_email=base_email,
            credential_key=cred_key,
            company_slug=payload.company_slug,
        )
        return resp.model_dump()

    @app.post("/ext/auth/otp", dependencies=[Depends(require_ext_auth)])
    def ext_auth_otp(payload: ExtAuthOtpRequest) -> dict[str, Any]:
        gmail_addr = os.environ.get("GMAIL_ADDRESS", "") or env_config.get("GMAIL_ADDRESS", "")
        gmail_pwd = os.environ.get("GMAIL_APP_PASSWORD", "") or env_config.get("GMAIL_APP_PASSWORD", "")
        if not gmail_addr or not gmail_pwd:
            return {"found": False, "otp_code": None, "magic_link": None}
        resp = auth.poll_otp_or_magic_link(
            gmail_address=gmail_addr,
            gmail_app_password=gmail_pwd,
            host=payload.host,
            target_email=payload.email,
            since_ts=payload.since_ts,
            processed_uids=state["processed_otp_uids"],
        )
        return resp.model_dump()

    @app.post("/ext/jobs/{job_id}/state", dependencies=[Depends(require_ext_auth)])
    async def ext_job_state(job_id: int, body: dict[str, Any]) -> dict[str, Any]:
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        target = FormState(str(body["form_state"]))
        try:
            new_fs = transition_form_state(
                conn,
                job_id,
                target,
                gate_reason=body.get("gate_reason"),
                gate_screenshot_path=body.get("gate_screenshot_path"),
            )
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        domain = urlparse(str(row["canonical_url"])).netloc.lower()
        if new_fs == FormState.CONFIRMED:
            state["domain_fail_streaks"][domain] = 0
            state["global_fail_streak"] = 0
        elif new_fs in (FormState.UNCONFIRMED, FormState.FAILED):
            state["domain_fail_streaks"][domain] = state["domain_fail_streaks"].get(domain, 0) + 1
            state["global_fail_streak"] += 1
            cb_fails = int(db.get_setting(conn, "CIRCUIT_BREAKER_FAILS"))
            if state["domain_fail_streaks"][domain] >= cb_fails:
                until = (db.utc_now() + timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
                state["paused_domains"][domain] = until
                db.log_event(conn, job_id, "DOMAIN_CIRCUIT_BREAKER_TRIPPED", {"domain": domain, "until": until})
                await bot.send_notification(
                    os.environ.get("TELEGRAM_BOT_TOKEN", ""),
                    os.environ.get("TELEGRAM_OWNER_ID", ""),
                    f"Circuit breaker: paused domain {domain} for 24h after {cb_fails} failures.",
                )
            if state["global_fail_streak"] >= 5:
                state["automation_paused"] = True
                db.log_event(conn, job_id, "GLOBAL_CIRCUIT_BREAKER_TRIPPED", {"streak": state["global_fail_streak"]})
                await bot.send_notification(
                    os.environ.get("TELEGRAM_BOT_TOKEN", ""),
                    os.environ.get("TELEGRAM_OWNER_ID", ""),
                    "Circuit breaker: auto-paused runner after 5 consecutive UNCONFIRMED/FAILED results.",
                )
        return {"job_id": job_id, "form_state": new_fs.value}

    @app.post("/ext/jobs/{job_id}/abort", dependencies=[Depends(require_ext_auth)])
    def ext_job_abort(job_id: int) -> dict[str, str]:
        try:
            new_js = transition_job_status(conn, job_id, JobStatus.SKIPPED, skip_reason=SkipReason.ABORTED)
            return {"status": new_js.value}
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/ext/evidence", dependencies=[Depends(require_ext_auth)])
    def ext_upload_evidence(body: dict[str, Any]) -> dict[str, str]:
        job_id = int(body["job_id"])
        attempt = "".join(ch for ch in str(body.get("attempt", "gate")) if ch.isalnum() or ch in ("_", "-")) or "gate"
        raw_b64 = str(body.get("image_b64", ""))
        if "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]
        img_bytes = base64.b64decode(raw_b64)
        target_dir = _safe_data_file(EVIDENCE_DIR, EVIDENCE_DIR / str(job_id))
        target_dir.mkdir(parents=True, exist_ok=True)
        target_file = _safe_data_file(EVIDENCE_DIR, target_dir / f"{attempt}.png")
        target_file.write_bytes(img_bytes)
        db.update_job_fields(conn, job_id, {"gate_screenshot_path": str(target_file)})
        return {"path": str(target_file)}

    @app.post("/ext/applications/confirm", dependencies=[Depends(require_ext_auth)])
    def ext_confirm_application(body: dict[str, Any]) -> dict[str, Any]:
        job_id = int(body["job_id"])
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        ensure_resume_ready_for_submission(Path(state["master_resume_path"]))
        if row["form_state"] == FormState.PENDING.value:
            transition_form_state(conn, job_id, FormState.SUBMITTING)
        transition_form_state(conn, job_id, FormState.CONFIRMED)
        app_id = db.create_or_update_application(
            conn,
            job_id=job_id,
            apply_method=ApplyMethod.GOOGLE_FORM,
            answers_snapshot=body.get("answers_snapshot") or {},
            confirmation_evidence=str(body.get("confirmation_evidence") or "Confirmed"),
            evidence_screenshot_path=row["gate_screenshot_path"],
            staged_pdf_path=row["staged_pdf_path"],
            applied_dir=RESUMES_APPLIED_DIR,
        )
        # Learn from human-filled answers so future forms reuse them from answer_cache
        for raw_k, raw_v in (body.get("answers_snapshot") or {}).items():
            val = str(raw_v or "").strip()
            if val and not str(raw_k).startswith("field_"):
                db.set_cached_answer(conn, form_solver.normalize_field_key(str(raw_k)), val)
        domain = urlparse(str(row["canonical_url"])).netloc.lower()
        state["domain_fail_streaks"][domain] = 0
        state["global_fail_streak"] = 0
        return {"app_id": app_id, "form_state": FormState.CONFIRMED.value}

    @app.post("/ext/applications/mark-applied", dependencies=[Depends(require_ext_auth)])
    def ext_mark_applied(body: dict[str, Any]) -> dict[str, Any]:
        canon = db.canonicalize_url(str(body["url"]))
        row = conn.execute("SELECT id FROM jobs WHERE canonical_url = ?", (canon,)).fetchone()
        if row is None:
            job_id = db.insert_job(
                conn,
                source=JobSource.TELEGRAM_BOT,
                url=canon,
                company=str(body.get("company") or "Manual"),
                role_title=str(body.get("role_title") or "Role"),
                status=JobStatus.APPLIED,
                form_state=FormState.CONFIRMED,
            )
        else:
            job_id = int(row["id"])
        app_id = db.create_or_update_application(
            conn,
            job_id=job_id,
            apply_method=ApplyMethod.MANUAL,
            confirmation_evidence=str(body.get("confirmation_evidence") or "Manual"),
        )
        return {"app_id": app_id, "job_id": job_id}

    @app.get("/ext/applications/check", dependencies=[Depends(require_ext_auth)])
    def ext_check_application(url: str, company: str = "", role: str = "") -> dict[str, Any]:
        canon = db.canonicalize_url(url)
        dedupe_key = db.compute_dedupe_key(company, role) if (company or role) else "__none__"
        is_dup, reason = db.check_dedupe(conn, canon, dedupe_key)
        return {"already_applied": is_dup, "reason": reason}

    # ------------------------------------------------------------------
    # Progress, Runner, Jobs & Settings APIs
    # ------------------------------------------------------------------

    @app.get("/api/runner/status", dependencies=[Depends(require_api_auth)])
    def api_runner_status() -> dict[str, Any]:
        return {
            "paused": state["automation_paused"],
            "paused_domains": state["paused_domains"],
            "forms_today": _count_forms_today(conn, display_tz),
            "daily_form_cap": int(db.get_setting(conn, "DAILY_FORM_CAP")),
            "emails_today": emailer.count_emails_sent_today(conn, display_tz),
            "daily_email_cap": int(db.get_setting(conn, "DAILY_EMAIL_CAP")),
            "run_window": db.get_setting(conn, "RUN_WINDOW"),
            "in_run_window": is_within_run_window(
                db.get_setting(conn, "RUN_WINDOW"), datetime.now(display_tz)
            ),
        }

    @app.post("/api/automation/pause", dependencies=[Depends(require_api_auth)])
    def api_pause() -> dict[str, bool]:
        state["automation_paused"] = True
        db.log_event(conn, None, "AUTOMATION_PAUSED", {})
        return {"paused": True}

    @app.post("/api/automation/resume", dependencies=[Depends(require_api_auth)])
    def api_resume() -> dict[str, bool]:
        state["automation_paused"] = False
        db.log_event(conn, None, "AUTOMATION_RESUMED", {})
        return {"paused": False}

    @app.post("/api/admin/clear-db", dependencies=[Depends(require_api_auth)])
    def api_clear_db() -> dict[str, bool]:
        """Clear jobs, applications, email_drafts, and events while preserving settings and caches."""
        conn.execute("DELETE FROM email_drafts")
        conn.execute("DELETE FROM applications")
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM events")
        conn.commit()
        return {"cleared": True}

    @app.get("/api/progress/summary", dependencies=[Depends(require_api_auth)])
    def api_progress_summary() -> dict[str, Any]:
        counts = {
            r["status"]: int(r["cnt"])
            for r in conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
        }
        awaiting_approval = int(
            conn.execute(
                "SELECT COUNT(*) FROM email_drafts WHERE state = ?",
                (EmailState.AWAITING_APPROVAL.value,),
            ).fetchone()[0]
        )
        submitted = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE form_state = ?", (FormState.SUBMITTED.value,)
            ).fetchone()[0]
        )
        confirmed = int(
            conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE form_state = ?", (FormState.CONFIRMED.value,)
            ).fetchone()[0]
        )
        followups_due = len(_query_applied_rows(conn, display_tz=display_tz, followup_due_only=True))
        return {
            "discovered": sum(counts.values()),
            "matched": counts.get(JobStatus.MATCHED.value, 0),
            "ready": counts.get(JobStatus.READY.value, 0),
            "submitted": submitted,
            "confirmed": confirmed,
            "awaiting_approval": awaiting_approval,
            "failed": counts.get(JobStatus.FAILED.value, 0),
            "followups_due": followups_due,
            "forms_today": _count_forms_today(conn, display_tz),
            "daily_form_cap": int(db.get_setting(conn, "DAILY_FORM_CAP")),
            "emails_today": emailer.count_emails_sent_today(conn, display_tz),
            "daily_email_cap": int(db.get_setting(conn, "DAILY_EMAIL_CAP")),
        }

    @app.get("/api/progress/jobs", dependencies=[Depends(require_api_auth)])
    def api_progress_jobs(
        status: str = "",
        source: str = "",
        q: str = "",
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.upper())
        if source:
            clauses.append("source = ?")
            params.append(source.upper())
        if q:
            clauses.append("(LOWER(company) LIKE ? OR LOWER(role_title) LIKE ?)")
            like = f"%{q.lower()}%"
            params.extend([like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM jobs {where} ORDER BY updated_at DESC, id DESC LIMIT 200",
            params,
        ).fetchall()
        needs_attention = conn.execute(
            "SELECT * FROM jobs WHERE form_state IN ('HUMAN_GATE', 'UNCONFIRMED', 'PARKED_DOMAIN_PAUSED') ORDER BY updated_at DESC"
        ).fetchall()
        return {
            "jobs": [dict(r) for r in rows],
            "needs_attention": [dict(r) for r in needs_attention],
        }

    @app.post("/api/jobs/{job_id}/skip", dependencies=[Depends(require_api_auth)])
    def api_job_skip(job_id: int) -> dict[str, str]:
        try:
            new_status = transition_job_status(
                conn, job_id, JobStatus.SKIPPED, skip_reason=SkipReason.USER_SKIPPED
            )
            return {"status": new_status.value}
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/retry", dependencies=[Depends(require_api_auth)])
    def api_job_retry(job_id: int, confirm_unconfirmed: bool = Query(default=False)) -> dict[str, str]:
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        fstate = FormState(row["form_state"])
        try:
            if fstate in (FormState.HUMAN_GATE, FormState.FAILED, FormState.PARKED_DOMAIN_PAUSED):
                new_fs = transition_form_state(conn, job_id, FormState.PENDING, manual_action=True)
                return {"form_state": new_fs.value}
            if fstate == FormState.UNCONFIRMED:
                new_fs = transition_form_state(
                    conn,
                    job_id,
                    FormState.PENDING,
                    manual_action=True,
                    allow_unconfirmed_retry=confirm_unconfirmed,
                )
                return {"form_state": new_fs.value}
            if JobStatus(row["status"]) == JobStatus.FAILED:
                new_js = transition_job_status(conn, job_id, JobStatus.PARSED)
                return {"status": new_js.value}
            raise HTTPException(status_code=400, detail="Job is not in a retryable state.")
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/open-in-jobbot", dependencies=[Depends(require_api_auth)])
    def api_job_open_in_jobbot(job_id: int) -> dict[str, Any]:
        row = db.get_job(conn, job_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Job not found.")
        db.log_event(conn, job_id, "OPEN_IN_JOBBOT_REQUESTED", {"url": row["canonical_url"]})
        return {"job_id": job_id, "url": row["canonical_url"]}

    @app.post("/api/scout/run", dependencies=[Depends(require_api_auth)])
    async def api_scout_run() -> dict[str, Any]:
        return await scout.run_scout(conn, env_config)

    @app.get("/api/settings", dependencies=[Depends(require_api_auth)])
    def api_get_settings() -> dict[str, str]:
        return db.get_all_settings(conn)

    @app.put("/api/settings", dependencies=[Depends(require_api_auth)])
    def api_put_settings(updates: dict[str, Any]) -> dict[str, str]:
        try:
            updated = db.update_settings(conn, updates)
            if "SCOUT_TIMES" in updates:
                _reschedule_scout_jobs()
            return updated
        except SettingsValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Email Approval Queue APIs
    # ------------------------------------------------------------------

    @app.get("/api/emails/pending", dependencies=[Depends(require_api_auth)])
    def api_emails_pending() -> dict[str, Any]:
        rows = conn.execute(
            """
            SELECT d.*, j.company, j.role_title, j.recruiter_email, j.faiss_score
            FROM email_drafts d
            JOIN jobs j ON j.id = d.job_id
            WHERE d.state IN ('AWAITING_APPROVAL', 'APPROVED', 'SENDING', 'SEND_FAILED')
            ORDER BY d.queued_at ASC, d.id ASC
            """
        ).fetchall()
        return {"drafts": [dict(r) for r in rows]}

    @app.patch("/api/emails/{draft_id}", dependencies=[Depends(require_api_auth)])
    def api_email_edit(draft_id: int, body: EmailEditBody) -> dict[str, Any]:
        draft = db.get_email_draft(conn, draft_id)
        if draft is None:
            raise HTTPException(status_code=404, detail="Draft not found.")
        if draft["state"] != EmailState.AWAITING_APPROVAL.value:
            raise HTTPException(status_code=400, detail="Only AWAITING_APPROVAL drafts can be edited.")
        new_subject = body.subject if body.subject is not None else draft["subject"]
        new_body = body.body if body.body is not None else draft["body"]
        conn.execute(
            "UPDATE email_drafts SET subject = ?, body = ? WHERE id = ?",
            (new_subject, new_body, draft_id),
        )
        db.log_event(conn, int(draft["job_id"]), "EMAIL_DRAFT_EDITED", {"draft_id": draft_id})
        return {"id": draft_id, "subject": new_subject, "body": new_body}

    @app.post("/api/emails/approve", dependencies=[Depends(require_api_auth)])
    async def api_emails_approve(payload: EmailBatchBody) -> dict[str, Any]:
        approved: list[int] = []
        errors: list[dict[str, Any]] = []
        for did in payload.draft_ids:
            try:
                draft = db.get_email_draft(conn, did)
                if draft is None:
                    errors.append({"draft_id": did, "error": "Not found"})
                    continue
                if draft["state"] != EmailState.AWAITING_APPROVAL.value:
                    errors.append({"draft_id": did, "error": f"Already {draft['state']}"})
                    continue
                transition_email_state(conn, did, EmailState.APPROVED)
                approved.append(did)
            except IllegalTransitionError as exc:
                errors.append({"draft_id": did, "error": str(exc)})

        gmail_addr = os.environ.get("GMAIL_ADDRESS", "") or env_config.get("GMAIL_ADDRESS", "")
        gmail_pwd = os.environ.get("GMAIL_APP_PASSWORD", "") or env_config.get("GMAIL_APP_PASSWORD", "")
        send_summary = {"sent": 0, "failed": 0, "deferred": len(approved)}
        if approved and gmail_addr and gmail_pwd:
            send_summary = await emailer.process_email_queue(
                conn,
                gmail_address=gmail_addr,
                gmail_app_password=gmail_pwd,
                display_tz=display_tz,
            )
        return {"approved": approved, "errors": errors, "queue": send_summary}

    @app.post("/api/emails/reject", dependencies=[Depends(require_api_auth)])
    def api_emails_reject(payload: EmailBatchBody) -> dict[str, Any]:
        rejected: list[int] = []
        for did in payload.draft_ids:
            try:
                transition_email_state(conn, did, EmailState.REJECTED_BY_USER)
                rejected.append(did)
            except IllegalTransitionError:
                pass
        return {"rejected": rejected}

    @app.post("/api/emails/{draft_id}/retry", dependencies=[Depends(require_api_auth)])
    async def api_email_retry(draft_id: int) -> dict[str, Any]:
        try:
            transition_email_state(conn, draft_id, EmailState.APPROVED)
        except IllegalTransitionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        gmail_addr = os.environ.get("GMAIL_ADDRESS", "") or env_config.get("GMAIL_ADDRESS", "")
        gmail_pwd = os.environ.get("GMAIL_APP_PASSWORD", "") or env_config.get("GMAIL_APP_PASSWORD", "")
        if gmail_addr and gmail_pwd:
            return await emailer.process_email_queue(
                conn, gmail_address=gmail_addr, gmail_app_password=gmail_pwd, display_tz=display_tz
            )
        return {"approved": draft_id}

    # ------------------------------------------------------------------
    # Applied Grid & Export APIs
    # ------------------------------------------------------------------

    @app.get("/api/applied", dependencies=[Depends(require_api_auth)])
    def api_applied_list(
        sort: str = "applied_at",
        dir: str = "desc",
        status: str = "",
        type: str = "",
        source: str = "",
        q: str = "",
        from_date: str = Query(default="", alias="from"),
        to_date: str = Query(default="", alias="to"),
        reply: str = "",
        followup_due: bool = False,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        items = _query_applied_rows(
            conn,
            display_tz=display_tz,
            sort=sort,
            direction=dir,
            status=status,
            apply_type=type,
            source=source,
            q=q,
            date_from=from_date,
            date_to=to_date,
            reply=reply,
            followup_due_only=followup_due,
        )
        total = len(items)
        start = (page - 1) * page_size
        paged = items[start : start + page_size]
        due_count = sum(1 for it in items if it["followup_due"])
        return {"items": paged, "total": total, "due_count": due_count, "page": page, "page_size": page_size}

    @app.get("/api/followups/summary", dependencies=[Depends(require_api_auth)])
    def api_followups_summary() -> dict[str, Any]:
        due = _query_applied_rows(conn, display_tz=display_tz, followup_due_only=True)
        return {"due_count": len(due), "items": due}

    @app.patch("/api/applied/{app_id}/notes", dependencies=[Depends(require_api_auth)])
    def api_applied_notes(app_id: int, body: NotesPatchBody) -> dict[str, Any]:
        row = conn.execute("SELECT job_id FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found.")
        conn.execute("UPDATE applications SET notes = ? WHERE id = ?", (body.notes, app_id))
        db.log_event(conn, int(row["job_id"]), "APPLICATION_NOTES_UPDATED", {"app_id": app_id})
        return {"id": app_id, "notes": body.notes}

    @app.patch("/api/applied/{app_id}/reply", dependencies=[Depends(require_api_auth)])
    def api_applied_reply(app_id: int, body: ReplyPatchBody) -> dict[str, Any]:
        row = conn.execute("SELECT job_id FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found.")
        now = db.utc_now_iso()
        conn.execute(
            """
            UPDATE applications
            SET reply_status = ?, reply_source = ?, last_reply_at = ?,
                reply_snippet = COALESCE(?, reply_snippet)
            WHERE id = ?
            """,
            (body.reply_status.value, ReplySource.MANUAL.value, now, body.reply_snippet, app_id),
        )
        db.log_event(
            conn,
            int(row["job_id"]),
            "APPLICATION_REPLY_MANUAL",
            {"app_id": app_id, "reply_status": body.reply_status.value},
        )
        return {"id": app_id, "reply_status": body.reply_status.value, "reply_source": ReplySource.MANUAL.value}

    @app.post("/api/applied/{app_id}/snooze", dependencies=[Depends(require_api_auth)])
    def api_applied_snooze(app_id: int, body: SnoozeBody) -> dict[str, Any]:
        row = conn.execute("SELECT job_id FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Application not found.")
        until = (db.utc_now() + timedelta(days=body.days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute("UPDATE applications SET followup_snooze_until = ? WHERE id = ?", (until, app_id))
        db.log_event(conn, int(row["job_id"]), "FOLLOWUP_SNOOZED", {"app_id": app_id, "until": until})
        return {"id": app_id, "followup_snooze_until": until}

    @app.post("/api/applied/{app_id}/followup-draft", dependencies=[Depends(require_api_auth)])
    def api_applied_followup_draft(app_id: int) -> dict[str, Any]:
        try:
            draft_id = emailer.draft_followup_email(conn, app_id)
            return {"draft_id": draft_id, "state": EmailState.AWAITING_APPROVAL.value}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/applied/{app_id}", dependencies=[Depends(require_api_auth)])
    def api_applied_delete(app_id: int) -> dict[str, bool]:
        deleted = db.delete_application(conn, app_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Application not found.")
        return {"deleted": True}

    @app.get("/api/applied/export.csv", dependencies=[Depends(require_api_auth)])
    def api_applied_export_csv(
        sort: str = "applied_at",
        dir: str = "desc",
        status: str = "",
        type: str = "",
        source: str = "",
        q: str = "",
        reply: str = "",
        followup_due: bool = False,
    ) -> StreamingResponse:
        items = _query_applied_rows(
            conn,
            display_tz=display_tz,
            sort=sort,
            direction=dir,
            status=status,
            apply_type=type,
            source=source,
            q=q,
            reply=reply,
            followup_due_only=followup_due,
        )
        buf = io.StringIO()
        writer = csv.writer(buf)
        headers = [
            "ID", "Applied At", "Company", "Role", "Source", "Type", "Status",
            "Days Since", "Reply", "Follow-up Due", "Match Score", "Resume",
            "Recruiter", "Job Link", "Evidence", "Notes",
        ]
        writer.writerow(headers)
        for it in items:
            writer.writerow(
                [
                    _sanitize_formula_cell(it["id"]),
                    _sanitize_formula_cell(it["applied_at"]),
                    _sanitize_formula_cell(it["company"]),
                    _sanitize_formula_cell(it["role_title"]),
                    _sanitize_formula_cell(it["source"]),
                    _sanitize_formula_cell(it["action_type"]),
                    _sanitize_formula_cell(it["status"]),
                    _sanitize_formula_cell(it["days_since"]),
                    _sanitize_formula_cell(it["reply_status"]),
                    _sanitize_formula_cell("Due" if it["followup_due"] else ""),
                    _sanitize_formula_cell(it["faiss_score"]),
                    _sanitize_formula_cell(it["resume_filename"]),
                    _sanitize_formula_cell(it["recruiter_email"]),
                    _sanitize_formula_cell(it["canonical_url"]),
                    _sanitize_formula_cell(it["confirmation_evidence"]),
                    _sanitize_formula_cell(it["notes"]),
                ]
            )
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="applications.csv"'},
        )

    @app.get("/api/applied/export.xlsx", dependencies=[Depends(require_api_auth)])
    def api_applied_export_xlsx(
        sort: str = "applied_at",
        dir: str = "desc",
        status: str = "",
        type: str = "",
        source: str = "",
        q: str = "",
        reply: str = "",
        followup_due: bool = False,
    ) -> StreamingResponse:
        items = _query_applied_rows(
            conn,
            display_tz=display_tz,
            sort=sort,
            direction=dir,
            status=status,
            apply_type=type,
            source=source,
            q=q,
            reply=reply,
            followup_due_only=followup_due,
        )
        wb = Workbook()
        ws = wb.active
        ws.title = "Applied"
        ws.freeze_panes = "A2"
        headers = [
            "ID", "Applied At", "Company", "Role", "Source", "Type", "Status",
            "Days Since", "Reply", "Follow-up Due", "Match Score", "Resume",
            "Recruiter", "Job Link", "Evidence", "Notes",
        ]
        ws.append(headers)
        for cell in ws[1]:
            cell.font = Font(bold=True)

        amber_fill = PatternFill(start_color="FFF3CD", end_color="FFF3CD", fill_type="solid")
        for it in items:
            row_vals = [
                it["id"],
                _sanitize_formula_cell(it["applied_at"]),
                _sanitize_formula_cell(it["company"]),
                _sanitize_formula_cell(it["role_title"]),
                _sanitize_formula_cell(it["source"]),
                _sanitize_formula_cell(it["action_type"]),
                _sanitize_formula_cell(it["status"]),
                it["days_since"],
                _sanitize_formula_cell(it["reply_status"]),
                "Due" if it["followup_due"] else "",
                it["faiss_score"] if it["faiss_score"] is not None else "",
                _sanitize_formula_cell(it["resume_filename"]),
                _sanitize_formula_cell(it["recruiter_email"]),
                _sanitize_formula_cell(it["canonical_url"]),
                _sanitize_formula_cell(it["confirmation_evidence"]),
                _sanitize_formula_cell(it["notes"]),
            ]
            ws.append(row_vals)
            if it["followup_due"]:
                for cell in ws[ws.max_row]:
                    cell.fill = amber_fill
            link_cell = ws.cell(row=ws.max_row, column=14)
            if urlparse(it["canonical_url"]).scheme in ("http", "https"):
                link_cell.hyperlink = it["canonical_url"]

        for col in ws.columns:
            max_len = max((len(str(c.value or "")) for c in col), default=10)
            ws.column_dimensions[col[0].column_letter].width = min(42, max(10, max_len + 2))

        out = io.BytesIO()
        wb.save(out)
        out.seek(0)
        return StreamingResponse(
            out,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="applications.xlsx"'},
        )

    # ------------------------------------------------------------------
    # Safe File Serving (/resume/* and /evidence/*)
    # ------------------------------------------------------------------

    @app.get("/resume/staged/{job_id}.pdf")
    def serve_staged_resume(request: Request, job_id: int) -> FileResponse:
        _require_dashboard_session(request, is_html=False)
        target = _safe_data_file(RESUMES_STAGING_DIR, RESUMES_STAGING_DIR / f"job_{job_id}.pdf")
        if not target.exists():
            raise HTTPException(status_code=404, detail="Staged resume not found.")
        return FileResponse(path=target, media_type="application/pdf", filename=target.name)

    @app.get("/resume/{app_id}.pdf")
    def serve_applied_resume(request: Request, app_id: int) -> FileResponse:
        _require_dashboard_session(request, is_html=False)
        row = conn.execute("SELECT resume_pdf_path, resume_filename FROM applications WHERE id = ?", (app_id,)).fetchone()
        if row is None or not row["resume_pdf_path"]:
            raise HTTPException(status_code=404, detail="Resume not found.")
        target = _safe_data_file(RESUMES_APPLIED_DIR, Path(str(row["resume_pdf_path"])))
        if not target.exists():
            raise HTTPException(status_code=404, detail="Resume file missing.")
        return FileResponse(path=target, media_type="application/pdf", filename=row["resume_filename"] or target.name)

    @app.get("/evidence/{job_id}/{attempt}.png")
    def serve_evidence(request: Request, job_id: int, attempt: str) -> FileResponse:
        _require_dashboard_session(request, is_html=False)
        target = _safe_data_file(EVIDENCE_DIR, EVIDENCE_DIR / str(job_id) / f"{attempt}.png")
        if not target.exists():
            raise HTTPException(status_code=404, detail="Evidence screenshot not found.")
        return FileResponse(path=target, media_type="image/png", filename=target.name)

    return app


app = create_app()
