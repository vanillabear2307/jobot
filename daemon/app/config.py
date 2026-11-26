"""Configuration, settings validation, and secret-safe structured logging."""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import dotenv_values, load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
RESUMES_STAGING_DIR = DATA_DIR / "resumes" / "staging"
RESUMES_APPLIED_DIR = DATA_DIR / "resumes" / "applied"
EVIDENCE_DIR = DATA_DIR / "evidence"
DEFAULT_DB_PATH = DATA_DIR / "jobs.db"
MASTER_RESUME_PATH = DATA_DIR / "master_resume.json"
JAKES_TEMPLATE_PATH = DATA_DIR / "jakes_resume.tex.j2"
ATS_TARGETS_PATH = DATA_DIR / "ats_targets.json"

SECRET_ENV_KEYS = (
    "GEMINI_API_KEY",
    "THEIRSTACK_API_KEY",
    "GMAIL_APP_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
    "EXTENSION_TOKEN",
    "DASHBOARD_TOKEN",
    "CREDENTIAL_KEY",
)

EDITABLE_SETTING_KEYS = (
    "MIN_MATCH_SCORE",
    "AUTO_SUBMIT_FORMS",
    "UNATTENDED_FORMS",
    "RUN_WINDOW",
    "DAILY_FORM_CAP",
    "PER_DOMAIN_DAILY_CAP",
    "APPLY_DELAY_MIN",
    "APPLY_DELAY_MAX",
    "MIN_FORM_CONFIDENCE",
    "CIRCUIT_BREAKER_FAILS",
    "DAILY_EMAIL_CAP",
    "SMTP_DELAY_MIN",
    "SMTP_DELAY_MAX",
    "FOLLOWUP_AFTER_DAYS",
    "MAX_FOLLOWUPS",
    "GHOST_AFTER_DAYS",
    "REPLY_POLL_MINUTES",
    "FOLLOWUP_DIGEST_TIME",
    "SCOUT_TIMES",
)

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_RUN_WINDOW_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d-(?:[01]\d|2[0-3]):[0-5]\d$")


class SettingsValidationError(ValueError):
    """Raised when an editable setting fails type or range validation."""


@dataclass(frozen=True)
class SettingSpec:
    """Validation specification for an editable setting."""

    kind: str  # "int", "float", "bool", "hhmm", "hhmm_list", "run_window"
    default: str
    min_val: float | None = None
    max_val: float | None = None


SETTING_SPECS: dict[str, SettingSpec] = {
    "MIN_MATCH_SCORE": SettingSpec("float", "0.62", 0.0, 1.0),
    "AUTO_SUBMIT_FORMS": SettingSpec("bool", "true"),
    "UNATTENDED_FORMS": SettingSpec("bool", "true"),
    "RUN_WINDOW": SettingSpec("run_window", ""),
    "DAILY_FORM_CAP": SettingSpec("int", "5", 0, 50),
    "PER_DOMAIN_DAILY_CAP": SettingSpec("int", "3", 0, 20),
    "APPLY_DELAY_MIN": SettingSpec("int", "90", 60, 3600),
    "APPLY_DELAY_MAX": SettingSpec("int", "300", 60, 7200),
    "MIN_FORM_CONFIDENCE": SettingSpec("float", "0.85", 0.5, 1.0),
    "CIRCUIT_BREAKER_FAILS": SettingSpec("int", "3", 1, 20),
    "DAILY_EMAIL_CAP": SettingSpec("int", "10", 0, 30),
    "SMTP_DELAY_MIN": SettingSpec("int", "120", 30, 3600),
    "SMTP_DELAY_MAX": SettingSpec("int", "480", 30, 7200),
    "FOLLOWUP_AFTER_DAYS": SettingSpec("int", "7", 1, 60),
    "MAX_FOLLOWUPS": SettingSpec("int", "2", 0, 5),
    "GHOST_AFTER_DAYS": SettingSpec("int", "30", 7, 180),
    "REPLY_POLL_MINUTES": SettingSpec("int", "15", 5, 1440),
    "FOLLOWUP_DIGEST_TIME": SettingSpec("hhmm", "09:00"),
    "SCOUT_TIMES": SettingSpec("hhmm_list", ""),
}


def validate_setting_value(key: str, raw_value: Any) -> str:
    """Validate and normalize a single editable setting to its string representation."""
    if key not in SETTING_SPECS:
        raise SettingsValidationError(f"Setting '{key}' is not editable.")
    spec = SETTING_SPECS[key]
    val_str = str(raw_value).strip() if raw_value is not None else ""

    if spec.kind == "int":
        try:
            num = int(val_str)
        except ValueError as exc:
            raise SettingsValidationError(f"{key} must be an integer, got '{val_str}'.") from exc
        if spec.min_val is not None and num < int(spec.min_val):
            raise SettingsValidationError(f"{key} must be >= {int(spec.min_val)}, got {num}.")
        if spec.max_val is not None and num > int(spec.max_val):
            raise SettingsValidationError(f"{key} must be <= {int(spec.max_val)}, got {num}.")
        return str(num)

    if spec.kind == "float":
        try:
            num_f = float(val_str)
        except ValueError as exc:
            raise SettingsValidationError(f"{key} must be a number, got '{val_str}'.") from exc
        if spec.min_val is not None and num_f < spec.min_val:
            raise SettingsValidationError(f"{key} must be >= {spec.min_val}, got {num_f}.")
        if spec.max_val is not None and num_f > spec.max_val:
            raise SettingsValidationError(f"{key} must be <= {spec.max_val}, got {num_f}.")
        return f"{num_f:.4f}".rstrip("0").rstrip(".") if "." in f"{num_f:.4f}" else str(num_f)

    if spec.kind == "bool":
        lowered = val_str.lower()
        if lowered in ("true", "1", "yes", "on"):
            return "true"
        if lowered in ("false", "0", "no", "off"):
            return "false"
        raise SettingsValidationError(f"{key} must be true or false, got '{val_str}'.")

    if spec.kind == "hhmm":
        if not _HHMM_RE.match(val_str):
            raise SettingsValidationError(f"{key} must be HH:MM (24h), got '{val_str}'.")
        return val_str

    if spec.kind == "hhmm_list":
        if val_str == "":
            return ""
        parts = [p.strip() for p in val_str.split(",") if p.strip()]
        for part in parts:
            if not _HHMM_RE.match(part):
                raise SettingsValidationError(
                    f"{key} must be comma-separated HH:MM values, invalid '{part}'."
                )
        return ",".join(parts)

    if spec.kind == "run_window":
        if val_str == "":
            return ""
        if not _RUN_WINDOW_RE.match(val_str):
            raise SettingsValidationError(
                f"{key} must be empty or HH:MM-HH:MM (24h), got '{val_str}'."
            )
        return val_str

    raise SettingsValidationError(f"Unsupported setting kind '{spec.kind}' for {key}.")


def validate_settings_pair_constraints(settings_map: dict[str, str]) -> None:
    """Validate cross-field constraints like min <= max delays."""
    apply_min = int(settings_map.get("APPLY_DELAY_MIN", SETTING_SPECS["APPLY_DELAY_MIN"].default))
    apply_max = int(settings_map.get("APPLY_DELAY_MAX", SETTING_SPECS["APPLY_DELAY_MAX"].default))
    if apply_min > apply_max:
        raise SettingsValidationError(
            f"APPLY_DELAY_MIN ({apply_min}) cannot exceed APPLY_DELAY_MAX ({apply_max})."
        )

    smtp_min = int(settings_map.get("SMTP_DELAY_MIN", SETTING_SPECS["SMTP_DELAY_MIN"].default))
    smtp_max = int(settings_map.get("SMTP_DELAY_MAX", SETTING_SPECS["SMTP_DELAY_MAX"].default))
    if smtp_min > smtp_max:
        raise SettingsValidationError(
            f"SMTP_DELAY_MIN ({smtp_min}) cannot exceed SMTP_DELAY_MAX ({smtp_max})."
        )


def load_env_config(env_path: Path | None = None) -> dict[str, str]:
    """Load configuration from .env file and process environment (process env wins)."""
    path = env_path or (BASE_DIR / ".env")
    file_vals: dict[str, str] = {}
    if path.exists():
        load_dotenv(path, override=False)
        raw = dotenv_values(path)
        file_vals = {k: v for k, v in raw.items() if v is not None}

    merged: dict[str, str] = {}
    for key, spec in SETTING_SPECS.items():
        merged[key] = os.environ.get(key, file_vals.get(key, spec.default))

    merged["LLM_MODEL"] = os.environ.get(
        "LLM_MODEL", file_vals.get("LLM_MODEL", "google-gla:gemini-2.5-flash")
    )
    merged["DISPLAY_TIMEZONE"] = os.environ.get(
        "DISPLAY_TIMEZONE", file_vals.get("DISPLAY_TIMEZONE", "Asia/Kolkata")
    )
    merged["CHROME_PATH"] = os.environ.get("CHROME_PATH", file_vals.get("CHROME_PATH", ""))
    merged["CHROME_PROFILE_DIR"] = os.environ.get(
        "CHROME_PROFILE_DIR", file_vals.get("CHROME_PROFILE_DIR", "data/chrome_profile")
    )
    merged["EXTENSION_HEARTBEAT_SECONDS"] = os.environ.get(
        "EXTENSION_HEARTBEAT_SECONDS", file_vals.get("EXTENSION_HEARTBEAT_SECONDS", "60")
    )
    merged["ENABLE_LINKEDIN"] = os.environ.get(
        "ENABLE_LINKEDIN", file_vals.get("ENABLE_LINKEDIN", "false")
    )
    merged["ENABLE_NAUKRI"] = os.environ.get(
        "ENABLE_NAUKRI", file_vals.get("ENABLE_NAUKRI", "false")
    )
    merged["EXTENSION_ID"] = os.environ.get("EXTENSION_ID", file_vals.get("EXTENSION_ID", ""))
    return merged


def get_display_timezone(tz_name: str = "Asia/Kolkata") -> ZoneInfo:
    """Return ZoneInfo for the configured display timezone."""
    return ZoneInfo(tz_name)


class SecretRedactingFilter(logging.Filter):
    """Logging filter that redacts known secret values from log messages."""

    def __init__(self, secrets: list[str] | None = None) -> None:
        super().__init__()
        if secrets is None:
            secrets = [os.environ.get(k, "") for k in SECRET_ENV_KEYS]
        self._secrets = [s for s in secrets if s and len(s) >= 4]

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for secret in self._secrets:
            if secret in msg:
                msg = msg.replace(secret, "***REDACTED***")
        record.msg = msg
        record.args = ()
        return True


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    """Configure structured logging with secret redaction."""
    logger = logging.getLogger("job_automator")
    if not logger.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
        handler.setFormatter(formatter)
        handler.addFilter(SecretRedactingFilter())
        logger.addHandler(handler)
    logger.setLevel(level)
    return logger
