"""Rate limits, the response cache and the job queue, with the in-memory backends.
Also shows why a per-replica SQLite ledger is not enough once there is more than one replica."""

from fastapi.testclient import TestClient

from llm_gateway.app import create_app
from llm_gateway.backends import SharedState
from llm_gateway.config import Settings
from llm_gateway.ledger import Ledger
from llm_gateway.router import Router
from llm_gateway.state import MemoryCache, MemoryJobQueue, MemoryRateLimiter
from llm_gateway.worker import process
from tests.conftest import FakeProvider, ok

KEYS = "team-a:secret-a:1.00:2,team-b:secret-b:1.00,tiny:secret-t:0.005"
BODY = {"messages": [{"role": "user", "content": "hi"}], "tier": "fast"}


def shared() -> SharedState:
    return SharedState(MemoryRateLimiter(), MemoryCache(), MemoryJobQueue())


def make(policy, provider, ledger=None, state=None):
    settings = Settings(client_keys=KEYS, db_path=":memory:")
    app = create_app(
        settings=settings,
        policy=policy,
        providers={"anthropic": provider},
        ledger=ledger or Ledger(":memory:"),
        state=state or shared(),
    )
    return TestClient(app), app


def test_rate_limit_returns_429_with_retry_after(policy):
    c, _ = make(policy, FakeProvider("anthropic", []))
    h = {"X-API-Key": "secret-a"}  # team-a is limited to 2 requests a minute
    assert [c.post("/v1/chat", json=BODY, headers=h).status_code for _ in range(3)] == [
        200,
        200,
        429,
    ]
    r = c.post("/v1/chat", json=BODY, headers=h)
    assert int(r.headers["Retry-After"]) > 0
    # team-b has no limit configured
    assert all(
        c.post("/v1/chat", json=BODY, headers={"X-API-Key": "secret-b"}).status_code == 200
        for _ in range(5)
    )


def test_cache_serves_a_repeat_for_free_and_only_to_the_same_client(policy):
    prov = FakeProvider("anthropic", [ok("haiku", 1000, 500)] * 3)
    c, _ = make(policy, prov)
    body = {**BODY, "cache": True}
    first = c.post("/v1/chat", json=body, headers={"X-API-Key": "secret-b"}).json()
    second = c.post("/v1/chat", json=body, headers={"X-API-Key": "secret-b"}).json()
    assert not first["cached"] and second["cached"]
    assert second["text"] == first["text"] and second["usage"]["cost_usd"] == 0.0
    assert len(prov.calls) == 1
    usage = c.get("/v1/usage", headers={"X-API-Key": "secret-b"}).json()
    assert usage["spent_today_usd"] == 0.0035  # the cache hit cost nothing

    # same question from another client is a miss: tenants never share answers
    c.post("/v1/chat", json=body, headers={"X-API-Key": "secret-t"})
    assert len(prov.calls) == 2


def test_cache_is_off_unless_asked_for(policy):
    prov = FakeProvider("anthropic", [])
    c, _ = make(policy, prov)
    for _ in range(2):
        assert not c.post("/v1/chat", json=BODY, headers={"X-API-Key": "secret-b"}).json()["cached"]
    assert len(prov.calls) == 2


def test_job_is_queued_processed_and_only_visible_to_its_owner(policy):
    state = shared()
    c, app = make(policy, FakeProvider("anthropic", [ok("haiku")]), state=state)
    h = {"X-API-Key": "secret-b"}
    r = c.post("/v1/jobs", json=BODY, headers=h)
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert c.get(f"/v1/jobs/{job_id}", headers=h).json()["status"] == "queued"

    keys = {"team-b": Settings(client_keys=KEYS).parsed_keys()["secret-b"]}
    assert process(state.jobs.pop(), app.state.router, keys, state.jobs) == "done"

    done = c.get(f"/v1/jobs/{job_id}", headers=h).json()
    assert done["status"] == "done" and done["result"]["usage"]["cost_usd"] == 0.0035
    assert c.get(f"/v1/jobs/{job_id}", headers={"X-API-Key": "secret-a"}).status_code == 404


def test_job_over_budget_fails_cleanly(policy):
    state = shared()
    c, app = make(policy, FakeProvider("anthropic", [ok("haiku")] * 3), state=state)
    h = {"X-API-Key": "secret-t"}  # $0.005 a day; each call costs $0.0035
    ids = [c.post("/v1/jobs", json=BODY, headers=h).json()["job_id"] for _ in range(3)]
    keys = {"tiny": Settings(client_keys=KEYS).parsed_keys()["secret-t"]}
    statuses = [process(state.jobs.pop(), app.state.router, keys, state.jobs) for _ in ids]
    assert statuses == ["done", "done", "failed"]
    assert "budget_exceeded" in c.get(f"/v1/jobs/{ids[2]}", headers=h).json()["error"]


def test_health_reports_which_storage_is_in_use(policy):
    c, _ = make(policy, FakeProvider("anthropic", []))
    assert c.get("/health").json()["storage"] == {
        "ledger": "sqlite",
        "rate_limit": "memory",
        "cache": "memory",
        "jobs": "memory",
    }


def test_per_replica_sqlite_lets_a_client_overspend(policy, key):
    """The problem the Postgres ledger fixes. Two replicas, each with its own SQLite ledger,
    each think the client has spent half of what it really has."""
    replicas = [
        Router(policy, {"anthropic": FakeProvider("anthropic", [])}, Ledger(":memory:"))
        for _ in range(2)
    ]
    from llm_gateway.router import BudgetExceeded
    from tests.conftest import MSGS

    served = 0
    for i in range(10):
        try:
            replicas[i % 2].route(key, "fast", MSGS, 100)  # load balancer alternates
            served += 1
        except BudgetExceeded:
            pass
    spent = sum(r.ledger.spend_today(key.name) for r in replicas)
    assert served == 6 and spent > 2 * key.daily_budget_usd  # $0.021 against a $0.01 budget
