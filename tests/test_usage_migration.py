import sqlite3

import pytest

from eaaf import usage
from eaaf.migrate_usage import migrate
from eaaf.policies import Application, ApplicationPolicy
from eaaf.usage_postgres import PostgresUsageStore


def app():
    return Application("hr", ApplicationPolicy(
        domain="HR", cost_center="DEMO-HR", key_env="TEST_KEY",
        allowed_models=["eaaf-mock-hr"], requests_per_day=3,
        monthly_budget_cents=6, request_cost_cents=2))


@pytest.fixture
def source(tmp_path):
    store = usage.UsageStore(tmp_path / "usage.sqlite3")
    store.initialize()
    event, _ = store.reserve(app(), "eaaf-mock-hr")
    store.finish(event, 200, 13)
    event, _ = store.reserve(app(), "eaaf-mock-hr")
    store.finish(event, 502)
    store.record_denial("unauthenticated", 401)
    # A previous month and a gap in IDs exercise history and sequence restoration.
    with sqlite3.connect(store.path) as db:
        db.execute("INSERT INTO events (id, occurred_at, application, decision, cost_cents) VALUES (42, '2020-01-01T00:00:00+00:00', 'hr', 'admitted', 2)")
    return store


def test_dry_run_changes_neither_source_nor_target(source, database):
    original = source.path.read_bytes()
    result = migrate(source.path, database)
    assert result["status"] == "dry_run"
    assert result["rows"] == 4
    assert source.path.read_bytes() == original
    with PostgresUsageStore(database)._connect() as db:
        assert db.execute("SELECT to_regclass('events')").fetchone()[0] is None


def test_import_preserves_reports_limits_sequence_and_retry(source, database):
    original = source.path.read_bytes()
    result = migrate(source.path, database, apply=True, writers_stopped=True)
    assert result["status"] == "imported"
    assert source.path.read_bytes() == original
    target = PostgresUsageStore(database)
    assert target.report() == source.report()
    assert migrate(source.path, database, apply=True, writers_stopped=True)["status"] == "already_imported"
    # Preserved failed calls continue to consume the same quota and budget.
    event, decision = target.reserve(app(), "eaaf-mock-hr")
    assert event == 43
    assert decision == "admitted"
    assert target.reserve(app(), "eaaf-mock-hr")[1] == "quota_exceeded"
    higher_quota = app()
    higher_quota.policy.requests_per_day = 20
    assert target.reserve(higher_quota, "eaaf-mock-hr")[1] == "budget_exceeded"
    with pytest.raises(ValueError, match="different history"):
        migrate(source.path, database, apply=True, writers_stopped=True)


def test_refuses_missing_confirmation_and_nonempty_destination(source, database):
    with pytest.raises(ValueError, match="Stop and drain"):
        migrate(source.path, database, apply=True)
    target = PostgresUsageStore(database)
    target.initialize()
    target.record_denial("unauthenticated", 401)
    before = target.report()
    with pytest.raises(ValueError, match="different history"):
        migrate(source.path, database, apply=True, writers_stopped=True)
    assert target.report() == before


def test_verification_failure_rolls_back_all_imported_events(source, database, monkeypatch):
    import eaaf.migrate_usage as migration
    original = migration.target_fingerprint
    calls = 0

    def corrupted_verification(db):
        nonlocal calls
        calls += 1
        result = original(db)
        if calls == 2:
            result["sha256"] = "verification-failure"
        return result

    monkeypatch.setattr(migration, "target_fingerprint", corrupted_verification)
    with pytest.raises(ValueError, match="verification failed"):
        migrate(source.path, database, apply=True, writers_stopped=True)
    assert PostgresUsageStore(database).report() == []


def test_unknown_schema_or_invalid_values_are_rejected_before_target_creation(source, database):
    with sqlite3.connect(source.path) as db:
        db.execute("UPDATE events SET cost_cents = -1 WHERE id = 1")
    with pytest.raises(ValueError, match="cost"):
        migrate(source.path, database, apply=True, writers_stopped=True)
    with PostgresUsageStore(database)._connect() as db:
        assert db.execute("SELECT to_regclass('events')").fetchone()[0] is None
    with sqlite3.connect(source.path) as db:
        db.execute("ALTER TABLE events ADD COLUMN unexpected TEXT")
    with pytest.raises(ValueError, match="schema"):
        migrate(source.path, database)
