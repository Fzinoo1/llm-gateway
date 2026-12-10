"""Against real Postgres and Redis. Each "replica" below is a separate app instance with its
own connections, as two pods would have. Skipped unless the test URLs are set; CI sets them.

    GATEWAY_TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/gateway_test
    GATEWAY_TEST_REDIS_URL=redis://localhost:6379/15
"""

import os

import pytest
from fastapi.testclient import TestClient

from llm_gateway.app import create_app
from llm_gateway.config import Settings
from llm_gateway.ledger import Ledger, LogEntry
from llm_gateway.worker import process
from tests.conftest import FakeProvider, ok

PG = os.getenv("GATEWAY_TEST_DATABASE_URL")
REDIS = os.getenv("GATEWAY_TEST_REDIS_URL")
needs_pg = pytest.mark.skipif(not PG, reason="GATEWAY_TEST_DATABASE_URL not set")
needs_redis = pytest.mark.skipif(not REDIS, reason="GATEWAY_TEST_REDIS_URL not set")

KEYS = "team-a:secret-a:0.01,team-b:secret-b:1.00,team-r:secret-r:1.00:3"
BODY = {"messages": [{"role": "user", "content": "hi"}], "tier": "fast"}


@pytest.fixture
def clean_pg():
    import psycopg

    from llm_gateway.ledger_pg import PostgresLedger

    PostgresLedger(PG)  # make sure the table exists
    with psycopg.connect(PG, autocommit=True) as c:
        c.execute("TRUNCATE requests")


@pytest.fixture
def clean_redis():
    import redis

    redis.Redis.from_url(REDIS).flushdb()


def replica(policy, provider=None, pg=False, rd=False):
    settings = Settings(
        client_keys=KEYS,
        db_path=":memory:",
        database_url=PG if pg else "",
        redis_url=REDIS if rd else "",
    )
    app = create_app(
        settings=settings,
        policy=policy,
        providers={"anthropic": provider or FakeProvider("anthropic", [])},
    )
    return TestClient(app), app, settings


# ---- Postgres ---------------------------------------------------------------------------


@needs_pg
def test_postgres_ledger_matches_the_sqlite_contract(clean_pg):
    from llm_gateway.ledger_pg import PostgresLedger

    for ledger in (Ledger(":memory:"), PostgresLedger(PG)):
        ledger.log(LogEntry("c", "fast", "anthropic", "haiku", 1000, 500, 0.0035, 40, "ok", False))
        ledger.log(LogEntry("c", "fast", "openai", "mini", 1000, 500, 0.00045, 60, "ok", True))
        ledger.log(LogEntry("c", "fast", None, None, 0, 0, 0, 0, "no_route", False, "down"))
        assert ledger.spend_today("c") == pytest.approx(0.00395)
        assert ledger.spend_today("someone-else") == 0
        rows = sorted(ledger.summary_today("c")["by_model"], key=lambda r: r["model"])
        assert [(r["model"], r["requests"], r["fallbacks"]) for r in rows] == [
            ("haiku", 1, 0),
            ("mini", 1, 1),
        ]


@needs_pg
def test_two_replicas_share_one_budget(policy, clean_pg):
    """team-a has $0.01 a day; each call costs $0.0035. With one shared ledger the fourth
    request is refused, whichever replica gets it. Compare the per-replica SQLite test in
    test_shared_state.py, where six get through."""
    a, *_ = replica(policy, pg=True)
    b, *_ = replica(policy, pg=True)
    h = {"X-API-Key": "secret-a"}
    codes = [
        (a if i % 2 == 0 else b).post("/v1/chat", json=BODY, headers=h).status_code
        for i in range(5)
    ]
    assert codes == [200, 200, 200, 402, 402]
    for client in (a, b):  # both replicas see the same spend
        assert client.get("/v1/usage", headers=h).json()["spent_today_usd"] == pytest.approx(0.0105)
    assert a.get("/health").json()["storage"]["ledger"] == "postgres"


# ---- Redis ------------------------------------------------------------------------------


@needs_redis
def test_rate_limit_is_counted_across_replicas(policy, clean_redis):
    a, *_ = replica(policy, rd=True)
    b, *_ = replica(policy, rd=True)
    h = {"X-API-Key": "secret-r"}  # 3 requests a minute in total, not per replica
    codes = [
        (a if i % 2 == 0 else b).post("/v1/chat", json=BODY, headers=h).status_code
        for i in range(4)
    ]
    assert codes == [200, 200, 200, 429]


@needs_redis
def test_cache_is_shared_across_replicas(policy, clean_redis):
    prov = FakeProvider("anthropic", [ok("haiku")])
    a, *_ = replica(policy, prov, rd=True)
    b, *_ = replica(policy, prov, rd=True)
    h, body = {"X-API-Key": "secret-b"}, {**BODY, "cache": True}
    assert not a.post("/v1/chat", json=body, headers=h).json()["cached"]
    assert b.post("/v1/chat", json=body, headers=h).json()["cached"]
    assert len(prov.calls) == 1


@needs_pg
@needs_redis
def test_job_submitted_on_one_replica_is_run_by_a_worker_and_read_on_another(
    policy, clean_pg, clean_redis
):
    from llm_gateway.backends import make_state

    a, _, settings = replica(policy, pg=True, rd=True)
    b, app_b, _ = replica(policy, FakeProvider("anthropic", [ok("haiku")]), pg=True, rd=True)
    h = {"X-API-Key": "secret-b"}
    job_id = a.post("/v1/jobs", json=BODY, headers=h).json()["job_id"]

    worker_queue = make_state(settings).jobs  # its own Redis connection, like a worker pod
    keys = {k.name: k for k in settings.parsed_keys().values()}
    job = worker_queue.pop(timeout_s=2)
    assert job["id"] == job_id
    assert process(job, app_b.state.router, keys, worker_queue) == "done"

    got = b.get(f"/v1/jobs/{job_id}", headers=h).json()
    assert got["status"] == "done" and got["result"]["model"] == "haiku"
    # the job was charged to the shared ledger like any live request
    assert a.get("/v1/usage", headers=h).json()["spent_today_usd"] == pytest.approx(0.0035)
    assert a.get("/health").json()["storage"]["jobs"] == "redis"
