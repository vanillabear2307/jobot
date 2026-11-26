# Job Application Automator: Final Build Prompt

*Paste everything below the line into your coding assistant. \[DECISION NEEDED\] means ask me before guessing. \[ASSUMPTION\] is a default I chose and you can change.*

---

## 1. Role & Goal

You are a senior full-stack and AI-systems engineer. Build a complete, local-first **Job Application Automator** in two decoupled parts. Write production-quality, tested, documented code with type hints.

1. **`daemon/` (local Python backend):** FastAPI + SQLite + PydanticAI + FAISS + sentence-transformers + Tectonic LaTeX + Gmail SMTP/IMAP + Telegram bot. It owns 100% of state, credentials, scraping, vector matching, LLM calls, PDF generation, email dispatch, reply tracking, decisions, caps, and the local web dashboard.
2. **`extension/` (Chrome extension, Manifest V3, plain JS, no build step):** the hands. It has zero LLM logic and zero API keys. It scrapes visible form and portal fields, proxies requests to `http://127.0.0.1:8000` through `background.js`, injects values and files, clicks Submit when allowed, and watches for confirmation. The only thing it persists is its pairing token (`chrome.storage.local`); per-session job tracking uses `chrome.storage.session`.

## 2. Environment

- Python 3.11+, Chrome stable. The daemon binds to `127.0.0.1:8000` only, with a single uvicorn worker (the scheduler must never run twice).
- **OS: Windows 10/11 (decided).** Target Windows only; do not build a Linux service. Launch path: `run_daemon.ps1` plus Task Scheduler instructions (Windows, keep awake in-process with `SetThreadExecutionState`). Use `pathlib` everywhere and keep subprocess calls portable.
- All timestamps are stored in UTC. Scheduled times and the UI use `DISPLAY_TIMEZONE` (default `Asia/Kolkata`).
- LLM provider and model are configurable via env. Use only legitimate API keys and free tiers within their terms. Never implement workarounds for provider rate or token limits.

## 3. Architecture

**Unattended mode uses a DEDICATED Chrome profile (JobBot) signed into a dedicated Google account.** It never touches my personal browser, personal Google account, or personal portal accounts.

- The daemon launches Chrome with `--user-data-dir=data/chrome_profile` when it starts (if `UNATTENDED_FORMS` is on), keeps it running, and restarts it if it dies (`chrome_launcher.py`). The extension is installed in that profile once, manually. \[ASSUMPTION: branded Chrome ignores `--load-extension`.\]
- At any time of day, while automation is running and not paused, the extension pulls at most one READY form job at a time from the daemon (`chrome.alarms` wake-ups, because MV3 service workers get suspended), opens it in its own tab in a dedicated window, fills, submits, and reports back. It acts ONLY on tabs it opened for a queued job, never on arbitrary pages.
- The daemon owns every decision (window, caps, kill switch, domain pauses). The extension executes. No Playwright, and no stealth or anti-detection tooling.
- There is no overnight schedule: the system runs anytime. The daemon keeps the PC awake while it is running and automation is not paused.
- Work that needs no browser (scouting, parsing, matching, tailoring, email drafting, reply polling) runs in the daemon regardless of Chrome.
- The JobBot Chrome window is simply left open and visible. Build no minimize, hide, or idle-detection features. Manual assist still works: I can open any page in the JobBot profile and click **Ingest & Fill** in the side panel.

## 4. Dedicated-Account Rules

- ONE dedicated Gmail account is used for: the Google login in the JobBot profile, Gmail SMTP sending, IMAP (OTP, magic links, reply tracking), and the contact email on the resume. I check it or forward it to my personal inbox.
- Portal accounts are created by the AuthAgent (`mode: SIGNUP`) using the dedicated email, with plus-addressing where allowed (`name+companyslug@gmail.com`) so each portal account is distinct and replies are attributable. Passwords are strong, unique per host, and stored encrypted.
- Provide a CLI command (`python -m app.cli export-credentials --out <file>`) that exports the credential store decrypted to a file I choose, for backup. It is the only record of those accounts.
- Never reuse a personal email, phone number, or password. If a portal requires SMS verification, park the job as a Human Gate.

## 5. Directory Structure

```text
job-automator/
├── README.md
├── daemon/
│   ├── .env.example          # all keys and flags in section 6
│   ├── requirements.txt
│   ├── run_daemon.ps1        # Windows launcher
│   ├── install_task.ps1      # registers the Windows scheduled task
│   ├── data/
│   │   ├── master_resume.json   # contact, education, experience, skills, project library,
│   │   │                        # default_project_ids, standing_answers (my pre-written answers
│   │   │                        # to recurring sensitive questions)
│   │   ├── jakes_resume.tex.j2  # Jake's template, Jinja2 delimiters \\VAR{} and \\BLOCK{}
│   │   ├── resumes/staging/     # temp PDFs, auto-purged if > 24h old
│   │   ├── resumes/applied/     # permanent 1:1 PDFs linked to applications
│   │   ├── chrome_profile/      # JobBot profile (gitignored, never exported)
│   │   ├── evidence/            # screenshots per job_id and attempt
│   │   └── jobs.db              # SQLite, WAL mode, busy_timeout set
│   ├── app/
│   │   ├── main.py              # FastAPI routes, APScheduler lifespan, dashboard
│   │   ├── db.py                # schema, label cache, dedupe, follow-up rule, cascade PDF delete
│   │   ├── orchestrator.py      # deterministic state machines, overnight/morning jobs
│   │   ├── chrome_launcher.py   # start/stop JobBot Chrome, heartbeat watchdog
│   │   ├── cli.py               # export-credentials and maintenance commands
│   │   ├── bot.py               # owner-locked Telegram bot, bulk-paste splitter, alert notifications (no approvals)
│   │   ├── templates/, static/  # Jinja2 + vanilla JS, vendored locally, no CDN
│   │   └── agents/ {schemas, scout, parser, matcher, tailor, emailer, form_solver, auth, replies}.py
│   └── tests/
└── extension/
    ├── manifest.json, background.js, content.js, sidepanel.html, sidepanel.js
```

## 6. Config Flags (`.env`)

**Secrets:** LLM key(s), `THEIRSTACK_API_KEY`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_OWNER_ID`, `EXTENSION_TOKEN`, `DASHBOARD_TOKEN`, `CREDENTIAL_KEY`.

**Behavior:**

| Flag | Default | Meaning |
| --- | --- | --- |
| `MIN_MATCH_SCORE` | 0.62 | FAISS cutoff (calibrate, see matcher) |
| `AUTO_SUBMIT_FORMS` / `UNATTENDED_FORMS` | true / true | allow automatic submit |
| `RUN_WINDOW` | off (anytime) | optional HH:MM-HH:MM limit on when forms may submit; unset means anytime |
| `DAILY_FORM_CAP` | 5 (raise after week 1) | applications per day |
| `PER_DOMAIN_DAILY_CAP` | 3 | per portal domain |
| `APPLY_DELAY_MIN/MAX` | 90 / 300 s | random gap between applications |
| `MIN_FORM_CONFIDENCE` | 0.85 | below this an answer becomes a Human Gate |
| `CIRCUIT_BREAKER_FAILS` | 3 | consecutive non-confirmed results on a domain pause it 24h |
| `DAILY_EMAIL_CAP` | 10 (max 15) | approved emails sent per day |
| `SMTP_DELAY_MIN/MAX` | 120 / 480 s | random gap between sends |
| `ENABLE_LINKEDIN`, `ENABLE_NAUKRI` | false | opt-in scraping |
| `FOLLOWUP_AFTER_DAYS` | 7 | follow-up due threshold |
| `MAX_FOLLOWUPS` | 2 | per application |
| `GHOST_AFTER_DAYS` | 30 | auto GHOSTED |
| `REPLY_POLL_MINUTES` | 15 | IMAP reply poll |
| `FOLLOWUP_DIGEST_TIME` | 09:00 | Telegram digest |
| `CHROME_PATH`, `CHROME_PROFILE_DIR` | auto, `data/chrome_profile` | JobBot Chrome |
| `EXTENSION_HEARTBEAT_SECONDS` | 60 | 3 missed beats restart Chrome and alert me |
| `DISPLAY_TIMEZONE` | Asia/Kolkata | UI and schedules |

A global **kill switch** (dashboard button and Telegram `/pause`) halts all automation and email sending instantly; `/resume` restores it. It is checked before every page action, not just before every job. EDITABLE SETTINGS: the values in .env are only first-run defaults. On first run, seed a settings table (key, value, updated\_at) from .env; after that the database is the source of truth. The dashboard has a Settings drawer (opened from the Progress page header, so there are still exactly two pages) to edit, with no restart needed: DAILY\_FORM\_CAP, PER\_DOMAIN\_DAILY\_CAP, DAILY\_EMAIL\_CAP, APPLY\_DELAY and SMTP\_DELAY ranges, MIN\_MATCH\_SCORE, MIN\_FORM\_CONFIDENCE, SCOUT\_TIMES, RUN\_WINDOW, the follow-up and ghost thresholds, and the circuit-breaker limits. Every setting has validated min and max bounds with hard ceilings (for example form cap 0-50 and email cap 0-30, so a typo cannot unleash a flood), changes apply immediately and are audited in the events log, and the endpoints need the session cookie and CSRF token. Secrets and tokens are never editable or shown in the UI. Add tests: out-of-range values are rejected, a changed cap takes effect without restart, and every change is logged.

## 7. SQLite Schema (`db.py`)

Seven tables (the six below plus a settings table: key, value, updated\_at). All writes go through `db.py` helpers (no raw SQL elsewhere).

**`jobs`:** `id`, `external_id`, `source` (`TELEGRAM_BOT|THEIRSTACK|ATS_FEED|LINKEDIN|NAUKRI`), `canonical_url` UNIQUE, `dedupe_key` (sha256 of normalized company+role; INDEXED, not unique), `company`, `role_title`, `recruiter_email`, `action_type` (`FORM|EMAIL|BOTH|PORTAL_APPLY`), `has_jd`, `role_hint`, `raw_post_text`, `parsed_json`, `faiss_score` (0-1; UI shows x100), `staged_pdf_path`, `status`, `skip_reason`, `form_state`, `gate_reason`, `gate_screenshot_path`, `created_at`, `updated_at`.

- `status` (pipeline stage): `RAW | PARSED | NEEDS_ROLE | MATCHED | READY | APPLIED | SKIPPED | FAILED`.
- `skip_reason`: `LOW_SCORE | DUPLICATE | USER_SKIPPED | ABORTED | NO_CONTACT`.
- `form_state` (FORM/PORTAL\_APPLY/BOTH): `NA | PENDING | SUBMITTING | SUBMITTED | CONFIRMED | UNCONFIRMED | HUMAN_GATE | FAILED | PARKED_DOMAIN_PAUSED`.
- A job becomes APPLIED when its form channel reaches SUBMITTED/CONFIRMED/UNCONFIRMED and/or its cold email is SENT. BOTH jobs run both channels independently and are APPLIED only when both are terminal. UNCONFIRMED counts as applied for dedupe.

**`email_drafts`** (a job has one cold email plus optional follow-ups): `id`, `job_id`, `kind` (`COLD|FOLLOWUP`), `followup_no`, `subject`, `body`, `attached_pdf`, `state`, `message_id` (generated by us with `email.utils.make_msgid`), `in_reply_to`, `send_idempotency_key` UNIQUE, `queued_at`, `sent_at`, `error`.

- `state`: `AWAITING_APPROVAL | APPROVED | SENDING | SENT | SEND_FAILED | REJECTED_BY_USER`.
- Drafts go straight to AWAITING\_APPROVAL as soon as they are written; there is no overnight hold or morning release.

**`answer_cache`:** `normalized_key` PRIMARY KEY, `answer_value`, `scope` (`GLOBAL|JOB_<id>`), `updated_at`. Never cache LLM-guessed answers to sensitive fields; those come only from `standing_answers`.

**`portal_credentials`:** `host` PRIMARY KEY, `email`, `password_encrypted` (key from `CREDENTIAL_KEY`, or OS keyring if available), `created_at`.

**`applications`** (created when the first channel is dispatched or confirmed): `id`, `job_id`, `company`, `role_title`, `company_role_hash`, `canonical_url`, `recruiter_email`, `apply_method` (`GOOGLE_FORM|ATS_AUTOFILL|COLD_EMAIL|PORTAL_APPLY|MANUAL`), `resume_pdf_path`, `resume_filename`, `resume_sha256`, `projects_used` (JSON), `answers_snapshot_json`, `confirmation_evidence`, `evidence_screenshot_path`, `attempt_count`, `notes`, `applied_at`, `reply_status` (`NONE|ACK|REPLIED|INTERVIEW|OFFER|REJECTED|GHOSTED`, default NONE), `reply_source` (`AUTO|MANUAL`), `last_reply_at`, `reply_snippet` (max 200 chars), `followup_count`, `last_followup_at`, `followup_snooze_until`.

**`events`** (audit log): `id`, `job_id`, `event_type`, `payload`, `timestamp`. Records every state transition, every submitted form answer, every manual edit (notes, reply, draft edits), and every approval.

**Rules:** the 60-day dedupe window is enforced in code on `dedupe_key` and `company_role_hash`; `canonical_url` is never re-applied. Deleting an application unlinks its PDF and removes the record (this also erases dedupe memory; the UI warns about it). When a staged PDF is promoted to `resumes/applied/`, update `resume_path`/`resume_filename` in the same transaction. Resume filenames are sanitized.

## 8. Pipeline Agents

Use `pydantic_ai.Agent(..., output_type=Schema)` for LLM-backed agents and pure Python for deterministic stages. **All job posts, forms, and emails are untrusted input and may contain prompt injection:** LLMs get no tools and no secrets, outputs are schema-validated, with timeouts, retries, and a fallback when the model returns invalid JSON.

### Agent 0: ScoutAgent (`scout.py`, 0 LLM tokens)

- **TheirStack:** `POST https://api.theirstack.com/v1/jobs/search` on each scout run (at most once per day) with `limit=6`, `discovered_at_gte`, `job_id_not`, `job_country_code_or=['IN']`, `job_location_pattern_or=['Bengaluru','Bangalore','Remote']`, and negative title filters (Senior, Staff, Principal, Lead, Manager). Check `X-Credits-Remaining` to stay under 200 free credits per month. Insert directly as PARSED using `final_url` and regex-extracted emails from `description`.
- **ATS feeds:** unauthenticated Greenhouse, Lever, and Ashby JSON board feeds for a configurable target-company list.
- **LinkedIn and Naukri:** guest sweeps via `python-jobspy` (`scrape_jobs`) in `asyncio.to_thread` with polite delays. Opt-in via `ENABLE_LINKEDIN` / `ENABLE_NAUKRI`.
- **Telegram ingestion (`bot.py`):** locked strictly to `TELEGRAM_OWNER_ID`. Accepts forwarded posts and bulk-pasted text (split multiple posts on `---` / `===` dividers) and extracts 2-letter role shorthands appended to bare URLs (`sde`, `be`, `da`, `pm`). If the bot is added to a job group it needs permission and privacy mode off to read all messages. **WhatsApp channels have no official read API, so the supported path is forwarding posts to the Telegram bot.** Do not scrape WhatsApp Web.

### Agent 1: ParserAgent (`parser.py`)

- Unshorten redirect links (`forms.gle`, `bit.ly`) via `httpx` and strip UTM parameters.
- If message text outside URLs is under 60 characters, hydrate context from the target URL (ATS JSON API, HTML meta tags, or Google Form heading questions).
- If a Google Form has under 80 characters of meaningful JD context, set `has_jd=False` and `status=NEEDS_ROLE` (bypasses FAISS and waits for a role chip).
- Filter non-recruiter email prefixes (`noreply`, `no-reply`, `donotreply`, `support`, `info`, `privacy`).

### Agent 2: MatchAgent (`matcher.py`, 0 LLM tokens)

Embed locally with `all-MiniLM-L6-v2` and compute cosine similarity against `master_resume.json` via FAISS. The model truncates around 256 tokens, so chunk the JD, match chunks against project-library chunks, and aggregate into one score. Drop postings below `MIN_MATCH_SCORE` unless `has_jd == False`. Chunked aggregation shifts the score distribution, so calibrate the threshold on a sample set and document the result.

### Agent 3: TailorAgent (`tailor.py`)

- Select **at most 2 projects** (`min_length=1, max_length=2`) plus reordered skill groups for the target discipline (SDE, Backend, Data Analyst, Product Manager, etc.) without inventing facts.
- If `has_jd == False` and no `role_hint`, use `default_project_ids[:2]` with no LLM call.
- Escape all LaTeX special characters (& % $ # \_ { } \~ ^ and backslash), render `jakes_resume.tex.j2`, and compile with `tectonic -X compile <tex_file> --outdir <dir>`. Check page count with `pypdf`; if more than 1 page, trim the lowest-ranked bullet and recompile until exactly 1 page. Write to `data/resumes/staging/job_<id>.pdf`. Document Tectonic's first-run bundle download.

### Agent 4: EmailAgent (`emailer.py`)

- Draft a concise 4-6 sentence plain-text email referencing the 2 chosen projects, with our own Message-ID.
- **EVERY email (cold or follow-up) requires explicit human approval.** There is no auto-send and no score-gated autopilot.
- Approvals happen ONLY on the `/dashboard/emails` page. Telegram approvals are shelved for now; do not build them. Telegram is used only for forwarding job posts in and for notification-only alerts.
- Send via Gmail SSL (`smtp.gmail.com:465`) from a throttled background queue honoring `DAILY_EMAIL_CAP` and the random SMTP delay. Idempotent per draft.

### Agent 5: FormAgent (`form_solver.py`)

- `POST /ext/autofill/resolve` accepts `{ url, role_hint, fields }`. If `role_hint` comes from a side-panel chip (or is detected in form options), recompile the 2-project PDF on demand.
- Resolve normalized labels against `answer_cache` first (0 tokens), then batch only uncached fields into ONE structured LLM call (exact option-string matches for radios and dropdowns), cache reusable answers, and return `{ job_id, answers, confidences, resume_b64, resume_name, gates }`.
- Use only facts from `master_resume.json` (including `standing_answers`). Never invent facts. Answers below `MIN_FORM_CONFIDENCE`, and sensitive fields (work authorization, salary expectation, demographics, disability or veteran status, legal attestations) not covered by `standing_answers`, are returned as gates.

### Agent 6: AuthAgent (`auth.py`)

- `POST /ext/auth/resolve`: return saved `{ email, password }` for a host, or generate and store a new strong password with a plus-addressed email (`mode: SIGNUP`).
- `POST /ext/auth/otp`: poll Gmail over SSL IMAP (`imap.gmail.com:993`) for messages arriving after `since_ts - 15s`, strip HTML with BeautifulSoup, and extract 4-8 digit OTP codes or verification magic links. **Read-only:** use `BODY.PEEK` and track processed UIDs; never mark messages as seen, move, or delete. Restrict to the expected sender or domain and a short time window.

### Agent 7: ReplyAgent (`replies.py`)

- Read-only IMAP poll every `REPLY_POLL_MINUTES`. EMAIL/BOTH jobs match by `In-Reply-To` / `References` against the stored `message_id` (high confidence). FORM/PORTAL jobs match by sender domain (company domain, known ATS domains) plus company name (low confidence); ambiguous matches appear as **Possible reply** for me to confirm.
- One structured LLM call classifies: `ACK_AUTOMATED | REPLY | INTERVIEW | REJECTION | OFFER | UNKNOWN`. An automated acknowledgement sets `reply_status=ACK` and does not count as a human reply.
- Store headers and a 200-character snippet only; never full bodies, and never send email content to the extension. Message content may trigger nothing except a `reply_status` update. A manual `reply_status` is never overwritten by auto-detection. GHOSTED reverts if a late reply arrives.

## 9. State Machines & Scheduler (`orchestrator.py`)

Explicit transition tables in code for `jobs.status`, `jobs.form_state`, and `email_drafts.state`. Every transition is persisted, idempotent, and crash-resumable; illegal transitions raise.

- **Pipeline:** RAW -> PARSED -> (NEEDS\_ROLE ->) MATCHED -> READY, or SKIPPED / FAILED.
- **Form:** PENDING -> SUBMITTING -> SUBMITTED -> CONFIRMED | UNCONFIRMED | HUMAN\_GATE | FAILED. HUMAN\_GATE -> PENDING only by my explicit action. **UNCONFIRMED is never auto-retried** (avoids duplicate submissions). On daemon, extension, or Chrome restart, any job stuck in SUBMITTING becomes UNCONFIRMED.
- **Email:** AWAITING\_APPROVAL (initial state when a draft is written) -> APPROVED -> SENDING -> SENT | SEND\_FAILED (manual retry) | REJECTED\_BY\_USER. Never SENT without APPROVED. Bulk approve is N independent persisted transitions, so a crash mid-batch never resends.
- **Scheduler (APScheduler, `DISPLAY_TIMEZONE`):** scouting is MANUAL-SCHEDULED: it runs only at the times I set (SCOUT\_TIMES in .env, for example 09:00,18:00; empty means never automatic), editable from the dashboard, plus a Run scout now button; nothing scouts on its own otherwise; staging cleanup hourly; reply poll every `REPLY_POLL_MINUTES`; follow-up digest at `FOLLOWUP_DIGEST_TIME`; daily GHOSTED sweep; Chrome health check and restart; optional form-submit limit: `RUN_WINDOW`.

## 10. Follow-up Logic (one function in `db.py`, used by API, dashboard, and digest)

```text
followup_due = (form CONFIRMED/SUBMITTED or cold email SENT)
  AND reply_status in (NONE, ACK)
  AND days_since_applied >= FOLLOWUP_AFTER_DAYS
  AND (followup_snooze_until is null or elapsed)
  AND followup_count < MAX_FOLLOWUPS
  AND days_since(last_followup_at or applied_at) >= FOLLOWUP_AFTER_DAYS
```

`days_since` is computed at query time, never stored (calendar days). **GHOSTED** when `days_since_applied >= GHOST_AFTER_DAYS` AND no reply AND (`followup_count >= MAX_FOLLOWUPS` OR no recruiter email). Follow-up drafts (`kind=FOLLOWUP`) are threaded (`In-Reply-To`, `Re:` subject), enter the approval queue labeled **Follow-up #N**, and follow the same approval, cap, and idempotency rules. Portal-only rows show **Due** as a reminder with no draft button. Sending a follow-up increments `followup_count` and sets `last_followup_at`. The optional Telegram daily digest is notification-only.

## 11. Unattended Form Submission Rules

The decision logic lives in the daemon (`GET /ext/jobs/next`); the extension carries it out.

- A job is handed out at any time of day (or only inside `RUN_WINDOW`, if one is set), and only when automation is not paused, `DAILY_FORM_CAP` and `PER_DOMAIN_DAILY_CAP` are not reached, the domain is not paused, and `APPLY_DELAY` has elapsed. The kill switch is checked via the daemon before every page action, with a local abort flag as a fallback if the daemon is unreachable.
- **Pre-submit validation** (all must pass, otherwise the job becomes HUMAN\_GATE and is not submitted): (1) every required field has an answer at or above `MIN_FORM_CONFIDENCE`; (2) no sensitive field outside `standing_answers`; (3) the resume attached successfully (filename shown on the page); (4) the page's company and role text matches the job record, which guards against redirects to the wrong posting; (5) no visible validation errors after fill.
- **Never bypass CAPTCHA, MFA, or SMS OTP, and never use solver services.** Detect them and park the job. Email OTP and magic links use the AuthAgent (opened in a second tab of the same window).
- **Human Gate in unattended mode:** capture a screenshot (`chrome.tabs.captureVisibleTab`, visible area only) and the reason, close the tab, move to the next job, and send a Telegram alert with the screenshot. The job waits in **Needs attention**. I resume it by opening the JobBot Chrome window at the saved URL (**Open in JobBot Chrome**), solving it by hand, and clicking Resume, or I mark it skipped.
- **After Submit:** wait up to 20 seconds for confirmation (URL transition such as `/formResponse`, `/thanks`, `/confirmation`, `/application-submitted`; confirmation text; or a success element). Upload a screenshot as evidence and call `POST /ext/applications/confirm`. No confirmation means UNCONFIRMED, never auto-retried.
- **Circuit breaker:** after `CIRCUIT_BREAKER_FAILS` consecutive non-confirmed results on one domain, pause that domain for 24 hours and alert me. After 5 consecutive UNCONFIRMED/FAILED results across all domains, auto-pause the whole runner.
- If the Google session in the JobBot profile expires, park Google Form jobs and alert me once instead of once per job.
- `chrome_launcher.py` health-checks the extension heartbeat; after 3 missed beats it restarts Chrome and alerts me.
- No stealth plugins, fingerprint spoofing, or anti-detection tooling.

## 12. Security (two route families)

- **`/ext/*` (extension):** header `X-Extension-Token` must equal `EXTENSION_TOKEN`; `Origin` must equal the extension's `chrome-extension://<id>`; no wildcard CORS; handle Private Network Access preflights. I paste the token into the side panel once.
- **`/dashboard/*`, `/api/*`, `/resume/*`, `/evidence/*` (browser UI):** login with `DASHBOARD_TOKEN`, HttpOnly + SameSite=Strict session cookie, and a CSRF token on every state-changing request.
- **All routes:** validate the `Host` header (127.0.0.1 or localhost only) to block DNS rebinding. `/health` is open and returns no data.
- The Telegram bot ignores every chat except `TELEGRAM_OWNER_ID`.
- Secrets live only in `.env`, are never logged, and are never sent to the extension. The extension receives only the portal credentials needed for the current host via `/ext/auth/resolve`.
- Render all scraped and email text with HTML auto-escaping. `/resume/*` and `/evidence/*` serve only files inside `data/`, rejecting path traversal. CSV and XLSX exports prefix any cell starting with `=`, `+`, `-`, or `@` to stop formula injection.

## 13. Daemon API

Specify request and response Pydantic models and error codes for every route before coding the extension.

**Extension (`/ext`):** `GET /ext/jobs/next`, `GET /ext/jobs/queue`, `POST /ext/heartbeat`, `POST /ext/autofill/resolve`, `POST /ext/auth/resolve`, `POST /ext/auth/otp`, `POST /ext/jobs/{id}/state` (SUBMITTING, SUBMITTED, CONFIRMED, UNCONFIRMED, HUMAN\_GATE with evidence), `POST /ext/jobs/{id}/abort`, `POST /ext/evidence` (screenshot upload), `POST /ext/applications/confirm`, `POST /ext/applications/mark-applied`, `GET /ext/applications/check`.

**Dashboard and UI:**

- Pages: `GET /dashboard/progress`, `GET /dashboard/emails`.
- Progress: `GET /api/progress/summary`, `GET /api/progress/jobs?status=&source=&q=`, `GET /api/runner/status`, `POST /api/jobs/{id}/skip`, `POST /api/jobs/{id}/retry`, `POST /api/jobs/{id}/open-in-jobbot`, POST /api/scout/run, GET and PUT /api/settings (all editable settings: caps, delays, thresholds, scout times).
- Emails: `GET /api/emails/pending`, `PATCH /api/emails/{draft_id}`, `POST /api/emails/approve {draft_ids}`, `POST /api/emails/reject {draft_ids}`, `POST /api/emails/{draft_id}/retry`.
- Applied: `GET /api/applied?sort=&dir=&status=&type=&source=&q=&from=&to=&reply=&followup_due=&page=&page_size=`, `PATCH /api/applied/{app_id}/notes`, `PATCH /api/applied/{app_id}/reply`, `POST /api/applied/{app_id}/snooze {days}`, `POST /api/applied/{app_id}/followup-draft`, `DELETE /api/applied/{app_id}`, `GET /api/applied/export.csv`, `GET /api/applied/export.xlsx` (openpyxl), `GET /api/followups/summary`.
- Control and files: `POST /api/automation/pause`, `POST /api/automation/resume`, `GET /resume/{app_id}.pdf`, `GET /resume/staged/{job_id}.pdf`, `GET /evidence/{job_id}/{attempt}.png`.

## 14. Local Dashboard: exactly two pages

Server-rendered Jinja2 plus vanilla JS (or htmx), vendored locally, no CDN. Shared top nav, a runner-status header (running / idle / paused / domain pauses, plus today's submitted count versus cap), a Run scout now button with a Settings drawer (caps, delays, thresholds, scout times), and a global **Pause / Resume** button.

### Page 1: `/dashboard/progress` (two tabs)

**Tab Pipeline:** summary cards (discovered, matched, ready, submitted, confirmed, awaiting approval, failed, follow-ups due, today's usage versus `DAILY_FORM_CAP` and `DAILY_EMAIL_CAP`); a table with company, role, source, score, action type, status and form state, updated time, and an audit-log link; filters, search, and auto-refresh every 5-10 seconds. A pinned **Needs attention** panel lists Human Gate, UNCONFIRMED, and domain-paused items with reason, screenshot thumbnail, and buttons: Open in JobBot Chrome, Skip, and Retry. Retry is allowed only for HUMAN\_GATE and FAILED, and never for UNCONFIRMED without a confirm dialog warning about duplicates.

**Tab Applied:** a Google-Sheets-style grid, one row per application, newest first.

- **Columns:** #, Applied at, Company, Role, Source, Apply type (colored chip; BOTH shows FORM + EMAIL), Status (CONFIRMED green, SUBMITTED blue, UNCONFIRMED amber, SENT green, FAILED red), Days since, Reply (NONE grey, ACK light blue, REPLIED green, INTERVIEW purple, OFFER bold green, REJECTED red, GHOSTED dark grey), Follow-up (Due amber chip, Snoozed until X, or Sent #n), Match score (0-100 with bar), Resume used (exact filename, clickable PDF, or PDF removed), Projects, Recruiter, Job link, Evidence (screenshot link plus confirmation text or email message-id), Notes.
- **Behavior:** sticky header; frozen #, Company, Role; gridlines, zebra rows, hover highlight, compact density, monospace dates and scores; sort by header; resizable and hideable columns remembered in localStorage; filter row (Status, Apply type, Source, text, date range) plus global search; cell selection with arrow keys; Ctrl+C copies a cell or range as tab-separated text; **editable columns are only Notes** (double-click, Enter saves, Esc cancels) **and Reply** (dropdown, logged, sets `reply_source=MANUAL`); a **Follow-up due** quick filter with count; a context menu (Snooze 3d/7d, Mark replied, Mark rejected, Draft follow-up, Delete with confirm); virtual scroll or pagination at 100+ rows; a footer with counts per status; Export CSV and XLSX honoring filters and sort (XLSX: frozen header, auto widths, colored status cells, amber due rows, hyperlinks).
- **Row styling:** follow-up due is a light amber row; INTERVIEW or OFFER gets a green left border; REJECTED and GHOSTED are dimmed.

### Page 2: `/dashboard/emails` (human approval queue, cold emails and follow-ups)

One row per draft in AWAITING\_APPROVAL: checkbox (**default unselected**), company, role, recipient, subject, score, attached PDF name, time queued, and a Follow-up #N label where relevant. Expanding a row shows the full body and a PDF preview; subject and body are editable inline (saved and logged). Controls: Select all, Deselect all, and an **N of M selected** counter. Actions: **Send selected** (confirm dialog with count) and **Reject selected**. Unselected rows stay untouched. Sends run in the throttled background queue (daily cap, random delay) with live per-row status (queued, sending, sent, failed with error) and per-row retry. Double approval never sends twice (idempotency key enforced in the DB). Selection state lives in the browser; approval state lives in SQLite.

## 15. Chrome Extension

- **`manifest.json`:** MV3; permissions `sidePanel`, `activeTab`, `scripting`, `storage`, `tabs`, `alarms`; `host_permissions: ['http://127.0.0.1:8000/*']`; job-site access through `optional_host_permissions: ['https://*/*']` requested at runtime.
- **`background.js`:** proxies ALL daemon fetches from content scripts (CORS and PNA) and attaches the token. The loop: `chrome.alarms` tick -> `GET /ext/jobs/next` -> open tab -> run the `content.js` state machine -> post result. All loop state lives in `chrome.storage.session`, never in service-worker memory. Sends a heartbeat every `EXTENSION_HEARTBEAT_SECONDS`. Tracks active `job_id` sessions and propagates them to child tabs via `chrome.tabs.onCreated` (`openerTabId`) and `chrome.tabs.onUpdated`. Watches confirmation URL transitions. Handles `VERIFY_MAGIC_LINK` (open the link in an inactive tab, wait for load, close it, reload the origin tab).
- **`content.js`:** dormant unless its tab is in an active apply session or I click **Ingest & Fill**. A recursive open Shadow DOM walker (`deepQueryAll`) and a 4-state page router:
  1. **LANDING:** find and click genuine Apply or Apply Manually CTAs; ignore social-login traps.
  2. **AUTH\_WALL:** fill login or signup forms; record `otpSinceTs` in session storage right before clicking Create Account or Send Code; handle single and split 6-box (`maxlength=1`) email OTPs via `ClipboardEvent('paste')` plus React native setters; route SMS OTPs to HUMAN\_GATE.
  3. **FORM\_STEP:** extract standard inputs plus Google Forms ARIA widgets (listitem, radio, checkbox, listbox roles); set values via native prototype setters plus `input`/`change`/`blur` events; attach the PDF via `DataTransfer` (or show the filename in the side panel for Google Drive pickers); click Save and Continue or Next on wizards. On the final step, after pre-submit validation passes, click Submit if `AUTO_SUBMIT_FORMS` is true and no gate applies; otherwise pause.
  4. **HUMAN\_GATE:** pause on CAPTCHAs (`recaptcha`, `hcaptcha`, `turnstile`), OAuth popups, SMS OTPs, low-confidence required fields, and uncovered sensitive fields; alert the side panel and daemon; resume via `MutationObserver` once solved. After clicking Submit, arm a 20-second `MutationObserver` plus the URL watcher for confirmation, then report CONFIRMED with evidence, or UNCONFIRMED on timeout.
- **`sidepanel.html` / `sidepanel.js`:** the queue from `GET /ext/jobs/queue`; 1-tap role chips (`[SDE]`, `[Backend]`, `[Data Analyst]`, `[PM]`, `[Top 2 Default]`); **Ingest & Fill**; **Run queue**; **Stop** (immediate abort flag); **Mark Applied**; an **Already Applied** warning banner from `GET /ext/applications/check`; Human Gate alerts; an Applied tab; and a link to `http://127.0.0.1:8000/dashboard`.

## 16. Safety & Compliance

- Emails always need human approval. Forms and portals run automatically except when a Human Gate triggers. Never bypass CAPTCHA or MFA.
- Every submitted form answer is stored in the audit log (`answers_snapshot_json` plus `events`).
- The README must state: LinkedIn and Naukri scraping and automated applications may violate those sites' terms; Gmail SMTP has sending limits and cold-email deliverability risk, especially from a new account (ramp slowly); automated submissions cannot be undone; use a dedicated Gmail account and a dedicated Chrome profile; some portals will block automation and many applications will park as Human Gates.

## 17. Tests (pytest)

- **Data and dedupe:** db helpers; dedupe at 59 versus 61 days; `canonical_url` uniqueness; BOTH job is one Applied row; resume link matches `resume_sha256`.
- **State machines:** every path and illegal transition; email never SENT without APPROVED; BOTH completes only when both channels finish; restart converts SUBMITTING to UNCONFIRMED and it is never retried.
- **Emails:** approving a draft twice sends once; bulk approve of 10 with `DAILY_EMAIL_CAP=5` sends 5 and leaves 5 queued; a follow-up draft cannot be approved twice.
- **Pipeline:** LaTeX escaping; 1-page verification loop; form\_solver cache and gate logic (low confidence, sensitive field, standing\_answers); OTP reader never marks mail seen; SIGNUP creates a distinct plus-address per host; credential export round-trips.
- **Security:** both route families (token, Origin, Host, CSRF); path traversal on `/resume/*` and `/evidence/*` rejected; exports escape formulas and honor filters.
- **Applied grid API:** filter, sort, and paginate; `followup_due` boundaries (day 6 versus 7, snoozed, replied, max follow-ups, portal-only); ACK does not clear due but a human REPLY does; manual reply never overwritten; GHOSTED reverts on late reply; `days_since` across timezone and DST.
- **Unattended:** `/ext/jobs/next` returns nothing outside RUN\_WINDOW (when one is set), when paused, over cap, or on a paused domain; kill switch mid-job aborts; wrong-company page fails validation; no-confirmation fixture yields UNCONFIRMED; CAPTCHA fixture parks and moves on; circuit breaker trips after 3 failures; missed heartbeat restarts Chrome and alerts; worker suspension mid-job resumes from `chrome.storage.session` without double-submitting. Use local fixture pages (plain form, multi-step wizard, React-controlled form, Google-Forms-like ARIA page, CAPTCHA page, never-confirms page).

## 18. Build Instructions

Build strictly phase by phase with complete code and **no TODO placeholders** (state explicitly what is out of scope). Stop after each phase and wait for my 'continue'. At the start of each phase list the files you will create; at the end give run and test commands plus acceptance checks.

1. **Phase 1:** `requirements.txt`, `.env.example`, `master_resume.json`, `jakes_resume.tex.j2`, `db.py`, `schemas.py`, `orchestrator.py` (transition tables plus tests), `tailor.py` (Tectonic 1-page compiler).
2. **Phase 2:** `parser.py`, `matcher.py` (with threshold calibration notes), `scout.py`, `bot.py` (ingest side).
3. **Phase 3:** `main.py` (security layer, scheduler), both dashboard pages, `emailer.py`, the email approval queue.
4. **Phase 4:** `form_solver.py`, `auth.py`, `replies.py`, follow-up logic and drafts, `cli.py`.
5. **Phase 5:** the complete `extension/` folder, `chrome_launcher.py`, the `/ext/*` runner endpoints, evidence capture, and the fixture-page tests.
6. **Phase 6:** `run_daemon.ps1, install_task``.ps1`, and the README (setup, dedicated-account walkthrough, troubleshooting, compliance notes).

**Quality bar:** type hints, ruff-clean, structured logging with no secrets, pytest as above.

## 19. Before Writing Any Code

Reply with: (1) ambiguities and \[DECISION NEEDED\] items, (2) the API contract and state-transition tables, and (3) a risk list. Then wait for my go-ahead.
