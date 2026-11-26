"""Telegram ingestion bot (strictly locked to TELEGRAM_OWNER_ID) and notification helper."""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app import db
from app.agents.parser import extract_recruiter_emails, extract_urls, infer_action_type
from app.agents.schemas import JobSource, JobStatus

logger = logging.getLogger("job_automator.bot")

ROLE_SHORTHANDS: dict[str, str] = {
    "sde": "SDE",
    "be": "Backend",
    "da": "Data Analyst",
    "pm": "Product Manager",
}

_DIVIDER_RE = re.compile(r"^\s*(?:-{3,}|={3,})\s*$", re.MULTILINE)
_SHORTHAND_AFTER_URL_RE = re.compile(
    r"https?://[^\s<>\"'\)\]]+\s+(sde|be|da|pm)\b", re.IGNORECASE
)


def is_authorized_chat(chat_id: int | str | None, owner_id: str | int | None) -> bool:
    """Return True only when chat_id matches configured TELEGRAM_OWNER_ID."""
    if chat_id is None or owner_id is None:
        return False
    owner_str = str(owner_id).strip()
    if not owner_str:
        return False
    return str(chat_id).strip() == owner_str


def split_bulk_posts(text: str) -> list[str]:
    """Split bulk-pasted job posts on --- or === divider lines."""
    if not text or not text.strip():
        return []
    parts = _DIVIDER_RE.split(text)
    return [part.strip() for part in parts if part.strip()]


def extract_role_shorthand(post_text: str) -> str | None:
    """Extract 2-3 letter role shorthand (sde, be, da, pm) appended to a bare URL."""
    match = _SHORTHAND_AFTER_URL_RE.search(post_text)
    if match:
        return ROLE_SHORTHANDS.get(match.group(1).lower())
    # Also support standalone token on the last line when post is just URL + shorthand
    tokens = post_text.strip().split()
    if len(tokens) == 2 and tokens[0].startswith(("http://", "https://")):
        return ROLE_SHORTHANDS.get(tokens[1].lower())
    return None


def ingest_post_text(conn: sqlite3.Connection, text: str) -> list[dict[str, Any]]:
    """Parse one or more bulk-pasted/forwarded posts and insert RAW jobs into SQLite."""
    results: list[dict[str, Any]] = []
    for post in split_bulk_posts(text):
        urls = extract_urls(post)
        emails = extract_recruiter_emails(post)
        role_hint = extract_role_shorthand(post)

        target_url: str | None = urls[0] if urls else None
        if target_url is None and emails:
            target_url = f"mailto:{emails[0]}"

        if target_url is None:
            results.append({"status": "ignored", "job_id": None, "url": None, "role_hint": role_hint})
            continue

        canon = db.canonicalize_url(target_url) if not target_url.startswith("mailto:") else target_url
        is_dup, dup_reason = db.check_dedupe(conn, canon, db.compute_dedupe_key("", ""))
        if is_dup and dup_reason == "DUPLICATE_URL":
            results.append({"status": "duplicate", "job_id": None, "url": canon, "role_hint": role_hint})
            continue

        action_type = infer_action_type(
            None if canon.startswith("mailto:") else canon,
            emails[0] if emails else None,
        )
        job_id = db.insert_job(
            conn,
            source=JobSource.TELEGRAM_BOT,
            url=canon,
            action_type=action_type,
            recruiter_email=emails[0] if emails else None,
            role_hint=role_hint,
            raw_post_text=post,
            status=JobStatus.RAW,
        )
        results.append({"status": "queued", "job_id": job_id, "url": canon, "role_hint": role_hint})
    return results


def build_telegram_application(
    conn: sqlite3.Connection,
    bot_token: str,
    owner_id: str,
    on_ingest: Callable[[list[int]], Awaitable[None]] | None = None,
) -> Any:
    """Build python-telegram-bot Application locked to TELEGRAM_OWNER_ID."""
    from telegram import Update
    from telegram.ext import Application, ContextTypes, MessageHandler, filters

    app = Application.builder().token(bot_token).build()

    async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if not is_authorized_chat(chat.id if chat else None, owner_id):
            logger.warning("Ignored unauthorized Telegram message from chat_id=%s", chat.id if chat else None)
            return

        msg = update.effective_message
        if msg is None:
            return
        text = msg.text or msg.caption or ""
        extra_urls = [
            e.url
            for e in (*(msg.entities or ()), *(msg.caption_entities or ()))
            if getattr(e, "url", None)
        ]
        if extra_urls:
            text = f"{text}\n" + "\n".join(extra_urls)
        logger.info("Telegram message received from chat_id=%s len=%d", chat.id if chat else None, len(text))
        if not text.strip():
            return

        outcomes = ingest_post_text(conn, text)
        queued_ids = [int(o["job_id"]) for o in outcomes if o["status"] == "queued" and o["job_id"] is not None]
        dup_count = sum(1 for o in outcomes if o["status"] == "duplicate")
        ignored_count = sum(1 for o in outcomes if o["status"] == "ignored")
        logger.info(
            "Telegram ingest outcomes: queued=%d duplicate=%d ignored=%d",
            len(queued_ids),
            dup_count,
            ignored_count,
        )

        if on_ingest and queued_ids:
            try:
                await on_ingest(queued_ids)
            except Exception:
                logger.exception("Telegram on_ingest failed for %s", queued_ids)

        reply = (
            f"Ingested: {len(queued_ids)} queued, {dup_count} duplicate(s), {ignored_count} ignored."
        )
        await msg.reply_text(reply)

    app.add_handler(MessageHandler(filters.TEXT | filters.CAPTION, handle_message))
    return app


async def send_notification(
    bot_token: str,
    owner_id: str,
    text: str,
    *,
    photo_path: Path | None = None,
) -> bool:
    """Send a notification-only Telegram message (or screenshot) to TELEGRAM_OWNER_ID."""
    if not bot_token.strip() or not owner_id.strip():
        return False
    try:
        from telegram import Bot

        bot = Bot(token=bot_token.strip())
        if photo_path is not None and photo_path.exists():
            with photo_path.open("rb") as fh:
                await bot.send_photo(chat_id=owner_id.strip(), photo=fh, caption=text[:1024])
        else:
            await bot.send_message(chat_id=owner_id.strip(), text=text[:4096])
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("Failed to send Telegram notification: %s", exc)
        return False
