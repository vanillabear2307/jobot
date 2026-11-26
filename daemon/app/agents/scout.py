"""ScoutAgent: 0-LLM-token job discovery from TheirStack, ATS feeds, and optional JobSpy."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from bs4 import BeautifulSoup

from app import db
from app.agents.parser import extract_recruiter_emails, infer_action_type
from app.agents.schemas import JobSource, JobStatus, ParsedJobOutput
from app.config import ATS_TARGETS_PATH

logger = logging.getLogger("job_automator.scout")

THEIRSTACK_URL = "https://api.theirstack.com/v1/jobs/search"
NEGATIVE_TITLE_TERMS = ("senior", "sr.", "staff", "principal", "lead", "manager", "director", "vp")


def _title_matches_filters(
    title: str,
    role_keywords: list[str] | None = None,
    negative_keywords: list[str] | None = None,
) -> bool:
    """Return True if title passes negative filter and optional positive keyword filter."""
    lowered = title.lower()
    neg = negative_keywords if negative_keywords is not None else list(NEGATIVE_TITLE_TERMS)
    if any(term.lower() in lowered for term in neg):
        return False
    if role_keywords:
        return any(kw.lower() in lowered for kw in role_keywords)
    return True


def _insert_scouted_job(
    conn: sqlite3.Connection,
    *,
    source: JobSource,
    url: str,
    company: str,
    role_title: str,
    description: str,
    external_id: str | None = None,
) -> int | None:
    """Dedupe and insert a pre-parsed scouted job directly as PARSED."""
    canon = db.canonicalize_url(url)
    dedupe_key = db.compute_dedupe_key(company, role_title)
    is_dup, _ = db.check_dedupe(conn, canon, dedupe_key)
    if is_dup:
        return None

    emails = extract_recruiter_emails(description)
    recruiter_email = emails[0] if emails else None
    action_type = infer_action_type(canon, recruiter_email)

    parsed = ParsedJobOutput(
        company=company,
        role_title=role_title,
        recruiter_email=recruiter_email,
        action_type=action_type,
        jd_summary=description[:500],
        required_skills=[],
    )
    return db.insert_job(
        conn,
        source=source,
        url=canon,
        company=company,
        role_title=role_title,
        action_type=action_type,
        external_id=external_id,
        recruiter_email=recruiter_email,
        has_jd=bool(description.strip()),
        raw_post_text=description[:8000],
        parsed_json=parsed.model_dump(),
        status=JobStatus.PARSED,
    )


def _theirstack_ran_today(conn: sqlite3.Connection) -> bool:
    """Ensure TheirStack is queried at most once per 24 hours."""
    cutoff = (datetime.now(UTC) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    row = conn.execute(
        """
        SELECT id FROM events
        WHERE event_type = 'SCOUT_THEIRSTACK_RUN' AND timestamp >= ?
        LIMIT 1
        """,
        (cutoff,),
    ).fetchone()
    return row is not None


async def scout_theirstack(
    conn: sqlite3.Connection,
    api_key: str,
    *,
    client: httpx.AsyncClient | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Query TheirStack jobs/search (at most once/day, limit=6, credit-checked)."""
    if not api_key.strip():
        return {"inserted": 0, "skipped": 0, "status": "no_api_key"}
    if not force and _theirstack_ran_today(conn):
        return {"inserted": 0, "skipped": 0, "status": "already_ran_today"}

    existing_rows = conn.execute(
        "SELECT external_id FROM jobs WHERE source = ? AND external_id IS NOT NULL",
        (JobSource.THEIRSTACK.value,),
    ).fetchall()
    seen_ids = [int(r["external_id"]) for r in existing_rows if str(r["external_id"]).isdigit()]

    discovered_since = (datetime.now(UTC) - timedelta(days=2)).strftime("%Y-%m-%d")
    payload: dict[str, Any] = {
        "limit": 6,
        "discovered_at_gte": discovered_since,
        "job_country_code_or": ["IN"],
        "job_location_pattern_or": ["Bengaluru", "Bangalore", "Remote"],
        "job_title_not": ["Senior", "Staff", "Principal", "Lead", "Manager"],
    }
    if seen_ids:
        payload["job_id_not"] = seen_ids

    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0)

    inserted = 0
    skipped = 0
    credits_remaining: str | None = None
    try:
        resp = await client.post(
            THEIRSTACK_URL,
            headers={
                "Authorization": f"Bearer {api_key.strip()}",
                "Content-Type": "application/json",
            },
            json=payload,
        )
        credits_remaining = resp.headers.get("X-Credits-Remaining")
        if credits_remaining is not None:
            logger.info("TheirStack X-Credits-Remaining: %s", credits_remaining)
            try:
                if int(credits_remaining) <= 0:
                    logger.warning("TheirStack credits exhausted (%s).", credits_remaining)
            except ValueError:
                pass

        resp.raise_for_status()
        data = resp.json()
        jobs_list = data.get("data", []) if isinstance(data, dict) else []

        for item in jobs_list:
            final_url = str(item.get("final_url") or item.get("url") or "").strip()
            if not final_url:
                continue
            title = str(item.get("job_title") or item.get("title") or "").strip()
            if not _title_matches_filters(title):
                skipped += 1
                continue
            company_obj = item.get("company_object") or {}
            company = str(
                company_obj.get("name") or item.get("company") or "Unknown Company"
            ).strip()
            desc = str(item.get("description") or "")
            ext_id = str(item.get("id") or "") or None
            job_id = _insert_scouted_job(
                conn,
                source=JobSource.THEIRSTACK,
                url=final_url,
                company=company,
                role_title=title,
                description=desc,
                external_id=ext_id,
            )
            if job_id is not None:
                inserted += 1
            else:
                skipped += 1

        db.log_event(
            conn,
            None,
            "SCOUT_THEIRSTACK_RUN",
            {
                "inserted": inserted,
                "skipped": skipped,
                "credits_remaining": credits_remaining,
            },
        )
        return {
            "inserted": inserted,
            "skipped": skipped,
            "credits_remaining": credits_remaining,
            "status": "ok",
        }
    except httpx.HTTPError as exc:
        logger.warning("TheirStack scout error: %s", exc)
        return {"inserted": inserted, "skipped": skipped, "status": "error", "error": str(exc)}
    finally:
        if owns_client:
            await client.aclose()


def load_ats_targets(path: Path = ATS_TARGETS_PATH) -> dict[str, Any]:
    """Load configurable ATS target boards and keyword filters."""
    if not path.exists():
        return {"greenhouse": [], "lever": [], "ashby": [], "role_keywords": [], "negative_title_keywords": []}
    return json.loads(path.read_text(encoding="utf-8"))


async def scout_ats_feeds(
    conn: sqlite3.Connection,
    *,
    targets_path: Path = ATS_TARGETS_PATH,
    client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """Poll unauthenticated Greenhouse, Lever, and Ashby JSON board feeds."""
    cfg = load_ats_targets(targets_path)
    role_keywords: list[str] = cfg.get("role_keywords", [])
    neg_keywords: list[str] = cfg.get("negative_title_keywords", list(NEGATIVE_TITLE_TERMS))

    owns_client = client is None
    if client is None:
        client = httpx.AsyncClient(timeout=20.0)

    inserted = 0
    skipped = 0
    errors = 0

    try:
        for board in cfg.get("greenhouse", []):
            if not board.get("enabled", True):
                continue
            slug = str(board["slug"]).strip()
            company = str(board.get("company") or slug).strip()
            try:
                resp = await client.get(
                    f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
                )
                resp.raise_for_status()
                for item in resp.json().get("jobs", []):
                    title = str(item.get("title") or "").strip()
                    url = str(item.get("absolute_url") or "").strip()
                    if not url or not _title_matches_filters(title, role_keywords, neg_keywords):
                        skipped += 1
                        continue
                    plain = BeautifulSoup(str(item.get("content") or ""), "lxml").get_text(" ", strip=True)
                    job_id = _insert_scouted_job(
                        conn,
                        source=JobSource.ATS_FEED,
                        url=url,
                        company=company,
                        role_title=title,
                        description=plain,
                        external_id=f"gh:{slug}:{item.get('id')}",
                    )
                    if job_id is not None:
                        inserted += 1
                    else:
                        skipped += 1
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Greenhouse scout failed for %s: %s", slug, exc)
                errors += 1

        for board in cfg.get("lever", []):
            if not board.get("enabled", True):
                continue
            slug = str(board["slug"]).strip()
            company = str(board.get("company") or slug).strip()
            try:
                resp = await client.get(f"https://api.lever.co/v0/postings/{slug}?mode=json")
                resp.raise_for_status()
                items = resp.json() if isinstance(resp.json(), list) else []
                for item in items:
                    title = str(item.get("text") or "").strip()
                    url = str(item.get("hostedUrl") or "").strip()
                    if not url or not _title_matches_filters(title, role_keywords, neg_keywords):
                        skipped += 1
                        continue
                    plain = str(item.get("descriptionPlain") or "")
                    job_id = _insert_scouted_job(
                        conn,
                        source=JobSource.ATS_FEED,
                        url=url,
                        company=company,
                        role_title=title,
                        description=plain,
                        external_id=f"lever:{slug}:{item.get('id')}",
                    )
                    if job_id is not None:
                        inserted += 1
                    else:
                        skipped += 1
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Lever scout failed for %s: %s", slug, exc)
                errors += 1

        for board in cfg.get("ashby", []):
            if not board.get("enabled", True):
                continue
            slug = str(board["slug"]).strip()
            company = str(board.get("company") or slug).strip()
            try:
                resp = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
                resp.raise_for_status()
                for item in resp.json().get("jobs", []):
                    title = str(item.get("title") or "").strip()
                    url = str(item.get("jobUrl") or "").strip()
                    if not url or not _title_matches_filters(title, role_keywords, neg_keywords):
                        skipped += 1
                        continue
                    plain = BeautifulSoup(
                        str(item.get("descriptionHtml") or item.get("descriptionPlain") or ""),
                        "lxml",
                    ).get_text(" ", strip=True)
                    job_id = _insert_scouted_job(
                        conn,
                        source=JobSource.ATS_FEED,
                        url=url,
                        company=company,
                        role_title=title,
                        description=plain,
                        external_id=f"ashby:{slug}:{item.get('id')}",
                    )
                    if job_id is not None:
                        inserted += 1
                    else:
                        skipped += 1
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Ashby scout failed for %s: %s", slug, exc)
                errors += 1
    finally:
        if owns_client:
            await client.aclose()

    return {"inserted": inserted, "skipped": skipped, "errors": errors}


async def scout_jobspy(
    conn: sqlite3.Connection,
    *,
    enable_linkedin: bool = False,
    enable_naukri: bool = False,
    search_term: str = "Software Engineer",
    location: str = "Bengaluru",
    results_wanted: int = 10,
) -> dict[str, int]:
    """Run opt-in guest sweeps for LinkedIn/Naukri via python-jobspy in asyncio.to_thread."""
    sites: list[str] = []
    if enable_linkedin:
        sites.append("linkedin")
    if enable_naukri:
        sites.append("naukri")
    if not sites:
        return {"inserted": 0, "skipped": 0, "errors": 0}

    def _scrape() -> Any:
        from jobspy import scrape_jobs

        return scrape_jobs(
            site_name=sites,
            search_term=search_term,
            location=location,
            results_wanted=results_wanted,
            hours_old=48,
        )

    inserted = 0
    skipped = 0
    errors = 0
    try:
        df = await asyncio.to_thread(_scrape)
        if df is None or getattr(df, "empty", True):
            return {"inserted": 0, "skipped": 0, "errors": 0}

        for _, row in df.iterrows():
            url = str(row.get("job_url") or "").strip()
            title = str(row.get("title") or "").strip()
            company = str(row.get("company") or "Unknown Company").strip()
            desc = str(row.get("description") or "")
            site_name = str(row.get("site") or "").lower()
            source = JobSource.NAUKRI if "naukri" in site_name else JobSource.LINKEDIN

            if not url or not _title_matches_filters(title):
                skipped += 1
                continue

            job_id = _insert_scouted_job(
                conn,
                source=source,
                url=url,
                company=company,
                role_title=title,
                description=desc,
            )
            if job_id is not None:
                inserted += 1
            else:
                skipped += 1
            await asyncio.sleep(0.05)
    except Exception as exc:  # noqa: BLE001
        logger.warning("JobSpy scout failed: %s", exc)
        errors += 1

    return {"inserted": inserted, "skipped": skipped, "errors": errors}


async def run_scout(
    conn: sqlite3.Connection,
    env_config: dict[str, str],
    *,
    targets_path: Path = ATS_TARGETS_PATH,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Run all configured 0-token scout sources and log summary."""
    theirstack_res = await scout_theirstack(
        conn, env_config.get("THEIRSTACK_API_KEY", ""), client=client
    )
    ats_res = await scout_ats_feeds(conn, targets_path=targets_path, client=client)

    enable_li = env_config.get("ENABLE_LINKEDIN", "false").lower() in ("true", "1", "yes")
    enable_naukri = env_config.get("ENABLE_NAUKRI", "false").lower() in ("true", "1", "yes")
    jobspy_res = await scout_jobspy(
        conn, enable_linkedin=enable_li, enable_naukri=enable_naukri
    )

    summary = {
        "theirstack": theirstack_res,
        "ats": ats_res,
        "jobspy": jobspy_res,
    }
    db.log_event(conn, None, "SCOUT_COMPLETED", summary)
    return summary
