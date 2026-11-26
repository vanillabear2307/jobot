"""Shared pytest fixtures for Phase 1 tests."""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

DAEMON_DIR = Path(__file__).resolve().parent.parent
if str(DAEMON_DIR) not in sys.path:
    sys.path.insert(0, str(DAEMON_DIR))

from app import db
from app.config import load_env_config


@pytest.fixture()
def conn(tmp_path: Path) -> sqlite3.Connection:
    """Provide a fresh, initialized SQLite connection in WAL mode."""
    db_file = tmp_path / "test_jobs.db"
    connection = db.get_connection(db_file)
    db.init_db(connection)
    db.seed_settings_from_env(connection, load_env_config(tmp_path / ".env.nonexistent"))
    yield connection
    connection.close()
