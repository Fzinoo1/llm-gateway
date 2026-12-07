from fastapi.testclient import TestClient

from llm_gateway.app import create_app
from llm_gateway.config import Settings
from llm_gateway.ledger import Ledger
from tests.conftest import FakeProvider, fail, ok


def make_client(policy, providers):
    settings = Settings(
        client_keys="team-a:secret-a:1.00,team-b:secret-b:0.0001", db_path=":memory:"
    )
    app = create_app(
        settings=settings, policy=policy, providers=providers, ledger=Ledger(":memory:")
    )
    return TestClient(app)


def test_auth_required(policy):
    c = make_client(policy, {})
    assert (
        c.post("/v1/chat", json={"messages": [{"role": "user", "content": "hi"}]}).status_code
        == 401
    )


def test_chat_round_trip_and_usage(policy):
    c = make_client(policy, {"anthropic": FakeProvider("anthropic", [ok("haiku", 1000, 500)])})
    h = {"X-API-Key": "secret-a"}
    r = c.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}], "tier": "fast"},
        headers=h,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "anthropic" and body["usage"]["cost_usd"] == 0.0035
    u = c.get("/v1/usage", headers=h).json()
    assert u["spent_today_usd"] == 0.0035 and u["by_model"][0]["model"] == "haiku"


def test_budget_returns_402(policy):
    c = make_client(policy, {"anthropic": FakeProvider("anthropic", [ok("haiku")] * 3)})
    h = {"X-API-Key": "secret-b"}
    body = {"messages": [{"role": "user", "content": "hi"}]}
    assert c.post("/v1/chat", json=body, headers=h).status_code == 200
    assert c.post("/v1/chat", json=body, headers=h).status_code == 402


def test_all_providers_down_returns_503_with_attempts(policy):
    c = make_client(
        policy,
        {
            "anthropic": FakeProvider("anthropic", [fail()]),
            "openai": FakeProvider("openai", [fail()]),
        },
    )
    r = c.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"X-API-Key": "secret-a"},
    )
    assert r.status_code == 503
    assert len(r.json()["detail"]["attempts"]) == 2


def test_health_and_metrics(policy):
    c = make_client(policy, {"anthropic": FakeProvider("anthropic", [ok("haiku")])})
    assert c.get("/health").json()["circuits"] == {"anthropic": "closed"}
    c.post(
        "/v1/chat",
        json={"messages": [{"role": "user", "content": "hi"}]},
        headers={"X-API-Key": "secret-a"},
    )
    text = c.get("/metrics").text
    assert "gateway_requests_total" in text and "gateway_cost_usd_total" in text


def test_validation(policy):
    c = make_client(policy, {})
    r = c.post("/v1/chat", json={"messages": [], "tier": "fast"}, headers={"X-API-Key": "secret-a"})
    assert r.status_code == 422
