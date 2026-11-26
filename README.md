# Job Application Automator (`JobBot`)

A local-first, human-in-the-loop job application daemon, Chrome MV3 extension, and two-page dashboard.

## 1. Setup

1. **Create & activate the Python virtual environment** (from `C:\job-automator\daemon`):
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```
2. **Install Tectonic** (for 1-page LaTeX resume compilation):
   - Install `tectonic` and ensure it is on `PATH`.
   - **First-run bundle download:** Tectonic downloads LaTeX packages from the internet the very first time it compiles `jakes_resume.tex.j2`. Run one test compile or `pytest tests/test_tailor.py` once while online so the local cache is populated.
3. **Configure `.env`**:
   - Copy `daemon\.env.example` to `daemon\.env`.
   - Fill in `GEMINI_API_KEY`, `EXTENSION_TOKEN`, `DASHBOARD_TOKEN`, `CREDENTIAL_KEY`, `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, `TELEGRAM_BOT_TOKEN`, and `TELEGRAM_OWNER_ID`.
   - `LLM_MODEL` is read only from `.env` (default `google-gla:gemini-2.5-flash`).
4. **Replace placeholders in `daemon\data\master_resume.json`**:
   - Replace every `<<PLACEHOLDER:...>>` marker with your real details and fill in `standing_answers`.
   - As a safety guard, the daemon **refuses form submission** while any `<<PLACEHOLDER:` marker remains.
5. **Configure ATS boards**:
   - Edit `daemon\data\ats_targets.json` and set `"enabled": true` for your target Greenhouse, Lever, and Ashby boards.
6. **Load the Chrome Extension**:
   - Open `chrome://extensions` in your dedicated Chrome profile, enable **Developer mode**, and click **Load unpacked** -> select `C:\job-automator\extension`.
   - Copy the extension ID (pinned via `manifest.json` `"key"`) into `EXTENSION_ID` in `daemon\.env`.
   - Open the JobBot side panel and paste `EXTENSION_TOKEN` once.

## 2. Dedicated-Account Walkthrough

- **Dedicated Gmail:** Create a dedicated Gmail account for job applications, enable 2FA, generate an **App Password** for `GMAIL_APP_PASSWORD`, and enable IMAP in Gmail settings. Use plus-addressing (`you+company@gmail.com`) via `AuthAgent` for portal signups.
- **Dedicated Chrome Profile:** Set `CHROME_PROFILE_DIR=data/chrome_profile` so `chrome_launcher.py` isolates JobBot's cookies and Google session from your personal browser.
- **Telegram & WhatsApp Ingestion:** Create a Telegram bot via `@BotFather`, put its token in `TELEGRAM_BOT_TOKEN`, and set `TELEGRAM_OWNER_ID` to your numeric Telegram user ID (all other chats are ignored). Forward WhatsApp job posts to your Telegram bot, or paste multiple posts separated by `---` / `===` (append `sde`, `be`, `da`, or `pm` to bare URLs for instant role hints).

## 3. Running the Daemon & Dashboard

- **Start manually (bound strictly to `127.0.0.1:8000`):**
  ```powershell
  .\run_daemon.ps1
  ```
- **Install Windows logon task:**
  ```powershell
  .\install_task.ps1
  # To remove:
  .\install_task.ps1 -Uninstall
  ```
- **Dashboard:** Open `http://127.0.0.1:8000/dashboard/progress` and log in with `DASHBOARD_TOKEN`.
  - **Progress -> Pipeline:** Summary cards, **Needs attention** panel (`HUMAN_GATE`, `UNCONFIRMED`, domain pauses), live job table, Settings drawer, and `Run scout now`.
  - **Progress -> Applied:** Google-Sheets-style grid with inline `Notes` & `Reply` editing, `Follow-up due` filter, context menu (Snooze, Draft follow-up, Delete), and formula-safe CSV/XLSX export.
  - **Emails (`/dashboard/emails`):** Human approval queue for all cold and follow-up emails. Every email starts in `AWAITING_APPROVAL` and is never sent without explicit approval.
- **CLI utilities:**
  ```powershell
  cd C:\job-automator\daemon
  .\.venv\Scripts\python.exe -m app.cli stats
  .\.venv\Scripts\python.exe -m app.cli reconcile
  .\.venv\Scripts\python.exe -m app.cli export-credentials creds.json
  ```

## 4. Troubleshooting

- **`placeholder_resume` from `/ext/jobs/next`:** `master_resume.json` still contains `<<PLACEHOLDER:` markers. Replace all placeholders before running unattended forms.
- **`UNCONFIRMED` jobs:** The daemon never auto-retries `UNCONFIRMED` jobs (including jobs interrupted mid-`SUBMITTING` on restart) to prevent duplicate applications. Verify manually, then use **Retry** with confirmation or **Skip** in **Needs attention**.
- **Domain or Global Circuit Breaker:** 3 consecutive `UNCONFIRMED`/`FAILED` results on one domain pause that domain for 24h; 5 consecutive failures across all domains auto-pause the runner.
- **Tectonic compile errors:** Ensure `tectonic` is installed and has completed its first-run package download.

## 5. Safety & Compliance

- **Terms of Service:** LinkedIn and Naukri scraping and automated applications may violate those sites' terms of service (`ENABLE_LINKEDIN` and `ENABLE_NAUKRI` are opt-in and disabled by default).
- **Email Deliverability:** Gmail SMTP has daily sending limits and cold-email deliverability risks, especially from a new account—ramp `DAILY_EMAIL_CAP` slowly.
- **Irreversible Submissions:** Automated form submissions cannot be undone.
- **Account Isolation:** Use a dedicated Gmail account and a dedicated Chrome profile (`CHROME_PROFILE_DIR`).
- **Human Gates & Anti-Bot:** Some portals will block automation and many applications will park as `HUMAN_GATE`. Never bypass CAPTCHAs, MFA, or SMS OTPs.
- **Human Approval:** Every cold email and follow-up draft requires explicit human approval on `/dashboard/emails`.
