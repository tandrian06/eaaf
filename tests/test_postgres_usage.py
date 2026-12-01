"""Integration tests use a dedicated disposable database, never the configured Core DB."""
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from datetime import UTC, datetime
import json
import multiprocessing
import os
import uuid

import httpx
import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
import pytest
from fastapi.testclient import TestClient

from eaaf import usage
from eaaf.gateway import create_app
from eaaf.policies import Application, ApplicationPolicy
from eaaf.usage_postgres import PostgresUsageStore


def application(quota=20, budget=4):
    return Application("hr", ApplicationPolicy(
        domain="HR", cost_center="DEMO-HR", key_env="TEST_KEY",
        allowed_models=["eaaf-mock-hr"], requests_per_day=quota,
        monthly_budget_cents=budget, request_cost_cents=2,
    ))


@pytest.fixture
def database():
    url = os.getenv("EAAF_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set EAAF_TEST_POSTGRES_URL for real PostgreSQL integration tests")
    name = "eaaf_test_" + uuid.uuid4().hex
    # Separate database avoids touching existing audit data, even on a developer server.
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(url, dbname=name)
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def reserve_in_process(url, quota, budget):
    store = PostgresUsageStore(url)
    event, decision = store.reserve(application(quota, budget), "eaaf-mock-hr")
    if decision == "admitted":
        store.finish(event, 200, 13)
    return decision


@pytest.mark.parametrize("quota,budget,denial", [(20, 4, "budget_exceeded"), (2, 100, "quota_exceeded")])
def test_processes_share_limits_and_audit(database, quota, budget, denial):
    store = PostgresUsageStore(database)
    store.initialize()
    with ProcessPoolExecutor(max_workers=4, mp_context=multiprocessing.get_context("spawn")) as pool:
        decisions = list(pool.map(reserve_in_process, [database] * 16, [quota] * 16, [budget] * 16))
    assert decisions.count("admitted") == 2
    assert decisions.count(denial) == 14
    # A new store sees committed data from all processes, including token accounting.
    report = PostgresUsageStore(database).report()
    assert sum(row["simulated_cost_cents"] for row in report) == 4
    assert sum(row["reported_total_tokens"] or 0 for row in report) == 26
    assert sum(row["requests"] for row in report) == 16
    json.dumps(report)


def test_parallel_initialization_and_utc_rollover(database, monkeypatch):
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: PostgresUsageStore(database).initialize(), range(4)))

    class Clock(datetime):
        current = datetime(2026, 12, 29, 23, 59, tzinfo=UTC)

        @classmethod
        def now(cls, tz):
            return cls.current

    monkeypatch.setattr(usage, "datetime", Clock)
    store = PostgresUsageStore(database)
    app = application(quota=1, budget=4)
    reserve = lambda: store.reserve(app, "eaaf-mock-hr")[1]
    assert reserve() == "admitted"
    assert reserve() == "quota_exceeded"
    Clock.current = datetime(2026, 12, 30, tzinfo=UTC)
    assert reserve() == "admitted"
    Clock.current = datetime(2026, 12, 31, tzinfo=UTC)
    assert reserve() == "budget_exceeded"
    Clock.current = datetime(2027, 1, 1, tzinfo=UTC)
    assert reserve() == "admitted"


def test_two_gateways_share_audit_and_fail_closed(database, monkeypatch):
    for domain in ("GLOBAL", "HR", "IT", "MARKETING"):
        monkeypatch.setenv(f"EAAF_{domain}_API_KEY", "test-" + domain.lower())
    monkeypatch.setenv("LITELLM_MASTER_KEY", "sk-test-proxy")
    # make_conninfo returns libpq syntax. Supply an equivalent URL through a patched factory
    # for the gateway exercise; URL selection is covered separately below.
    monkeypatch.setattr("eaaf.gateway.usage_store", lambda: PostgresUsageStore(database))
    calls = []

    def upstream(request):
        calls.append(request)
        return httpx.Response(200, json={"object": "chat.completion", "choices": [
            {"message": {"role": "assistant", "content": "ok"}}]})

    headers = {"Authorization": "Bearer test-hr"}
    body = {"model": "eaaf-mock-hr", "messages": [{"role": "user", "content": "PRIVATE_TEXT"}]}
    with TestClient(create_app(httpx.MockTransport(upstream))) as first, \
            TestClient(create_app(httpx.MockTransport(upstream))) as second:
        assert first.get("/readyz").status_code == 200
        assert first.post("/v1/chat/completions", headers=headers, json=body).status_code == 200
        assert second.app.state.usage.report()[0]["requests"] == 1
        # Simulate unavailable storage while leaving both Gateway processes running.
        monkeypatch.setattr(second.app.state.usage, "_connect", lambda **kw: psycopg.connect("host=127.0.0.1 port=1 connect_timeout=1"))
        response = second.post("/v1/chat/completions", headers=headers, json=body)
        assert response.status_code == 503
        assert response.json() == {"detail": "Usage store unavailable"}
        assert len(calls) == 1
        assert second.get("/readyz").status_code == 503
        assert second.get("/healthz").status_code == 200
    with PostgresUsageStore(database)._connect() as db:
        rows = db.execute("SELECT * FROM events").fetchall()
    assert "PRIVATE_TEXT" not in repr(rows)


def test_factory_selects_postgres_without_exposing_credentials(monkeypatch):
    monkeypatch.setenv("EAAF_DATABASE_URL", "postgresql://user:secret@localhost/eaaf")
    assert isinstance(usage.usage_store(), PostgresUsageStore)
    assert "secret" not in repr(usage.usage_store())
    monkeypatch.setenv("EAAF_DATABASE_URL", "unsupported://private")
    with pytest.raises(ValueError, match="must be a PostgreSQL"):
        usage.usage_store()
