"""Shared usage ledger. Reservations are serialized per application in PostgreSQL."""
import psycopg
from psycopg.rows import dict_row

from eaaf import usage
from eaaf.usage import UsageStore


class PostgresUsageStore(UsageStore):
    def __init__(self, database_url: str):
        self._database_url = database_url

    def _connect(self, **kwargs):
        db = psycopg.connect(self._database_url, connect_timeout=5,
                            options="-c lock_timeout=5000 -c statement_timeout=15000", **kwargs)
        # The aggregate following a waited lock must see the preceding commit.
        db.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
        return db

    def initialize(self) -> None:
        with self._connect() as db:
            # Multiple workers may initialize an empty database together.
            db.execute("SELECT pg_advisory_xact_lock(1161904454, 1)")
            db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id BIGSERIAL PRIMARY KEY,
                    occurred_at TEXT NOT NULL,
                    application TEXT,
                    domain TEXT,
                    cost_center TEXT,
                    model TEXT,
                    decision TEXT NOT NULL,
                    cost_cents BIGINT NOT NULL DEFAULT 0,
                    status_code INTEGER,
                    total_tokens BIGINT
                )
            """)
            db.execute("""CREATE INDEX IF NOT EXISTS events_application_time
                          ON events (application, occurred_at) WHERE cost_cents > 0""")

    def check(self) -> None:
        with self._connect() as db:
            db.execute("SELECT 1 FROM events LIMIT 1")

    @staticmethod
    def _insert(db, now, application, model, decision, cost_cents, status_code) -> int:
        return db.execute("""
            INSERT INTO events
              (occurred_at, application, domain, cost_center, model, decision, cost_cents, status_code)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id
        """, (now.isoformat(), application.name if application else None,
              application.policy.domain if application else None,
              application.policy.cost_center if application else None,
              model, decision, cost_cents, status_code)).fetchone()[0]

    def record_denial(self, decision, status_code, application=None) -> None:
        with self._connect() as db:
            self._insert(db, usage.datetime.now(usage.UTC), application, None, decision, 0, status_code)

    def reserve(self, application, model) -> tuple[int, str]:
        policy = application.policy
        with self._connect() as db:
            # Stable server-side hash: every replica uses the same transaction lock.
            # A collision only serializes unrelated applications; it cannot bypass a limit.
            db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       ("eaaf:usage:" + application.name,))
            now = usage.datetime.now(usage.UTC)
            day = now.date().isoformat()
            month = day[:7]
            next_month = f"{now.year + (now.month == 12):04d}-{now.month % 12 + 1:02d}"
            requests, spend = db.execute("""
                SELECT COUNT(CASE WHEN substr(occurred_at, 1, 10) = %s THEN 1 END),
                       COALESCE(SUM(cost_cents), 0)
                FROM events
                WHERE application = %s AND occurred_at >= %s AND occurred_at < %s AND cost_cents > 0
            """, (day, application.name, month, next_month)).fetchone()
            if requests >= policy.requests_per_day:
                decision, cost, status = "quota_exceeded", 0, 429
            elif spend + policy.request_cost_cents > policy.monthly_budget_cents:
                decision, cost, status = "budget_exceeded", 0, 429
            else:
                decision, cost, status = "admitted", policy.request_cost_cents, None
            event = self._insert(db, now, application, model, decision, cost, status)
            return event, decision

    def finish(self, event_id, status_code, total_tokens=None) -> None:
        with self._connect() as db:
            decision = {200: "completed", 404: "knowledge_no_match"}.get(status_code, "upstream_failure")
            db.execute("""UPDATE events SET decision = %s, status_code = %s, total_tokens = %s
                          WHERE id = %s AND decision = 'admitted'""",
                       (decision, status_code, total_tokens, event_id))

    def report(self) -> list[dict]:
        with self._connect(row_factory=dict_row) as db:
            return db.execute("""
                SELECT substr(occurred_at, 1, 7) AS month_utc, application, domain, cost_center,
                       decision, COUNT(*) AS requests,
                       SUM(cost_cents)::bigint AS simulated_cost_cents,
                       SUM(total_tokens)::bigint AS reported_total_tokens
                FROM events
                GROUP BY month_utc, application, domain, cost_center, decision
                ORDER BY month_utc, application NULLS FIRST, domain NULLS FIRST,
                         cost_center NULLS FIRST, decision
            """).fetchall()
