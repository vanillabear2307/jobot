"""CLI utilities for credential export/import, reconciliation, scouting, and DB stats."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
from pathlib import Path

from app import db
from app.agents import auth, scout
from app.config import DEFAULT_DB_PATH, load_env_config
from app.orchestrator import reconcile_on_startup


def export_credentials(conn: sqlite3.Connection, credential_key: str, out_path: Path) -> int:
    """Decrypt and export stored portal credentials to a JSON file."""
    rows = conn.execute("SELECT host, email, password_encrypted, created_at FROM portal_credentials").fetchall()
    exported = [
        {
            "host": str(r["host"]),
            "email": str(r["email"]),
            "password": auth.decrypt_secret(str(r["password_encrypted"]), credential_key),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]
    out_path.write_text(json.dumps(exported, indent=2), encoding="utf-8")
    return len(exported)


def import_credentials(conn: sqlite3.Connection, credential_key: str, in_path: Path) -> int:
    """Import portal credentials from JSON and encrypt them with CREDENTIAL_KEY."""
    items = json.loads(in_path.read_text(encoding="utf-8"))
    count = 0
    for item in items:
        enc = auth.encrypt_secret(str(item["password"]), credential_key)
        db.save_portal_credential(conn, str(item["host"]), str(item["email"]), enc)
        count += 1
    return count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobbot-cli", description="JobBot Daemon CLI")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH, help="SQLite DB path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("reconcile", help="Reconcile SUBMITTING jobs to UNCONFIRMED")
    sub.add_parser("scout", help="Run configured 0-token scout sources")
    sub.add_parser("stats", help="Print job and application counts")

    exp_p = sub.add_parser("export-credentials", help="Export decrypted portal credentials")
    exp_p.add_argument("out_file", type=Path)

    imp_p = sub.add_parser("import-credentials", help="Import and encrypt portal credentials")
    imp_p.add_argument("in_file", type=Path)

    args = parser.parse_args(argv)
    env_cfg = load_env_config()
    conn = db.get_connection(args.db)
    db.init_db(conn)

    try:
        if args.command == "reconcile":
            ids = reconcile_on_startup(conn)
            print(f"Reconciled {len(ids)} job(s): {ids}")
            return 0
        if args.command == "scout":
            res = asyncio.run(scout.run_scout(conn, env_cfg))
            print(json.dumps(res, indent=2))
            return 0
        if args.command == "stats":
            jobs_cnt = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            apps_cnt = conn.execute("SELECT COUNT(*) FROM applications").fetchone()[0]
            print(json.dumps({"jobs": jobs_cnt, "applications": apps_cnt}))
            return 0
        if args.command == "export-credentials":
            key = os.environ.get("CREDENTIAL_KEY", "")
            cnt = export_credentials(conn, key, args.out_file)
            print(f"Exported {cnt} credential(s).")
            return 0
        if args.command == "import-credentials":
            key = os.environ.get("CREDENTIAL_KEY", "")
            cnt = import_credentials(conn, key, args.in_file)
            print(f"Imported {cnt} credential(s).")
            return 0
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
