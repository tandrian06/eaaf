"""Offline, verified SQLite-to-PostgreSQL usage import. Dry-run by default."""
import argparse
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import sqlite3

import psycopg
from psycopg import sql

from eaaf.usage_postgres import PostgresUsageStore

COLUMNS = ("id", "occurred_at", "application", "domain", "cost_center", "model",
           "decision", "cost_cents", "status_code", "total_tokens")
SELECT = "SELECT " + ", ".join(COLUMNS) + " FROM events ORDER BY id"
MAX_INT = 2**63 - 1


def fingerprint(rows):
    digest = hashlib.sha256()
    result = {"rows": 0, "cost_cents": 0, "total_tokens": 0, "max_id": 0}
    for row in rows:
        event_id, occurred, app, domain, center, model, decision, cost, status, tokens = row
        if not isinstance(event_id, int) or not 0 < event_id < MAX_INT:
            raise ValueError("Invalid event ID or no sequence capacity remaining")
        date = datetime.fromisoformat(occurred)
        if date.utcoffset() != timedelta(0):
            raise ValueError("Event timestamps must explicitly use UTC")
        if not isinstance(cost, int) or not 0 <= cost <= MAX_INT:
            raise ValueError("Invalid simulated cost")
        if tokens is not None and (not isinstance(tokens, int) or not 0 <= tokens <= MAX_INT):
            raise ValueError("Invalid token count")
        if status is not None and (not isinstance(status, int) or not 100 <= status <= 599):
            raise ValueError("Invalid HTTP status")
        if not isinstance(decision, str) or not decision:
            raise ValueError("Missing audit decision")
        if any(value is not None and (not isinstance(value, str) or "\0" in value)
               for value in (occurred, app, domain, center, model, decision)):
            raise ValueError("Invalid audit metadata")
        result["rows"] += 1
        result["cost_cents"] += cost
        result["total_tokens"] += tokens or 0
        result["max_id"] = event_id
        digest.update((json.dumps(list(row), ensure_ascii=True, separators=(",", ":")) + "\n").encode())
    result["sha256"] = digest.hexdigest()
    return result


def target_fingerprint(db):
    with db.cursor(name="eaaf_import_verification") as cursor:
        cursor.execute(SELECT)
        return fingerprint(cursor)


def migrate(source: Path, database_url: str, *, apply=False, writers_stopped=False):
    if apply and not writers_stopped:
        raise ValueError("Stop and drain all Gateways, then confirm writers_stopped")
    # Apply holds SQLite's writer lock throughout the import; never create a missing source.
    mode = "rw" if apply else "ro"
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=5)) as local:
        local.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
        actual = tuple(row[1] for row in local.execute("PRAGMA table_info(events)"))
        if actual != COLUMNS:
            raise ValueError("Unrecognized SQLite events schema; migration requires review")
        original = fingerprint(local.execute(SELECT))
        store = PostgresUsageStore(database_url)
        if apply:
            store.initialize()
        with store._connect() as db:
            exists = db.execute("SELECT to_regclass('events') IS NOT NULL").fetchone()[0]
            if not exists:
                return {"status": "dry_run", **original}
            if apply:
                db.execute("LOCK TABLE events IN ACCESS EXCLUSIVE MODE")
            current = target_fingerprint(db)
            if current["rows"]:
                if current == original:
                    return {"status": "already_imported", **original}
                raise ValueError("Destination contains a different history; refusing to merge or overwrite")
            if not apply:
                return {"status": "dry_run", **original}
            with db.cursor().copy("COPY events (" + ", ".join(COLUMNS) + ") FROM STDIN") as copy:
                for row in local.execute(SELECT):
                    copy.write_row(row)
            if target_fingerprint(db) != original:
                raise ValueError("Imported history verification failed")
            schema, sequence = db.execute("""
                SELECT n.nspname, c.relname FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE c.oid = pg_get_serial_sequence('events', 'id')::regclass
            """).fetchone()
            # ALTER SEQUENCE is transactional, unlike setval().
            db.execute(sql.SQL("ALTER SEQUENCE {} RESTART WITH {}").format(
                sql.Identifier(schema, sequence), sql.Literal(original["max_id"] + 1)))
        return {"status": "imported", **original}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--confirm-writers-stopped", action="store_true")
    args = parser.parse_args()
    url = os.getenv("EAAF_MIGRATION_DATABASE_URL", "")
    if not url.startswith(("postgresql://", "postgres://")):
        parser.error("Set EAAF_MIGRATION_DATABASE_URL to the target PostgreSQL URL")
    try:
        result = migrate(args.source, url, apply=args.apply, writers_stopped=args.confirm_writers_stopped)
    except (sqlite3.Error, psycopg.Error, ValueError, TypeError, OSError):
        raise SystemExit("Migration could not be confirmed. Keep Gateways stopped; check source/schema, target history and database access before retrying.") from None
    # Never print the connection URL or audit rows.
    print(json.dumps({key: result[key] for key in ("status", "rows", "cost_cents", "total_tokens")}))


if __name__ == "__main__":
    main()
