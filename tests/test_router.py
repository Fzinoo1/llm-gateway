import pytest

from llm_gateway.circuit import CircuitBreaker
from llm_gateway.config import ClientKey
from llm_gateway.router import BudgetExceeded, NoRouteAvailable, Router
from tests.conftest import MSGS, FakeProvider, fail, ok


def test_primary_wins_and_is_priced(policy, ledger, key):
    anth = FakeProvider("anthropic", [ok("haiku", 1000, 500)])
    r = Router(policy, {"anthropic": anth, "openai": FakeProvider("openai", [])}, ledger)
    res = r.route(key, "fast", MSGS, 100)
    assert res.provider == "anthropic" and not res.fallback_used
    # 1000 in @ $1/M + 500 out @ $5/M
    assert res.cost_usd == pytest.approx(0.001 + 0.0025)
    assert ledger.spend_today("team-a") == pytest.approx(0.0035)


def test_retriable_failure_falls_back(policy, ledger, key):
    anth = FakeProvider("anthropic", [fail(retriable=True)])
    oai = FakeProvider("openai", [ok("mini")])
    res = Router(policy, {"anthropic": anth, "openai": oai}, ledger).route(key, "fast", MSGS, 100)
    assert res.provider == "openai" and res.fallback_used
    assert res.attempts and "anthropic/haiku" in res.attempts[0]


def test_non_retriable_failure_stops_routing(policy, ledger, key):
    anth = FakeProvider("anthropic", [fail(retriable=False)])
    oai = FakeProvider("openai", [ok("mini")])
    with pytest.raises(NoRouteAvailable):
        Router(policy, {"anthropic": anth, "openai": oai}, ledger).route(key, "fast", MSGS, 100)
    assert oai.calls == []  # a 400-class error is the caller's fault; do not retry elsewhere


def test_budget_hard_stop(policy, ledger):
    key = ClientKey(name="t", secret="s", daily_budget_usd=0.003)
    anth = FakeProvider("anthropic", [ok("haiku", 1000, 500)] * 3)  # $0.0035 each
    r = Router(policy, {"anthropic": anth}, ledger)
    r.route(key, "fast", MSGS, 100)
    with pytest.raises(BudgetExceeded):
        r.route(key, "fast", MSGS, 100)
    assert len(anth.calls) == 1  # the second request never reached a provider


def test_budget_alert_fires_once(policy, ledger):
    key = ClientKey(name="t", secret="s", daily_budget_usd=0.0035)
    alerts: list[str] = []
    anth = FakeProvider("anthropic", [ok("haiku", 1000, 500)] * 5)
    r = Router(policy, {"anthropic": anth}, ledger, alert=alerts.append)
    r.route(key, "fast", MSGS, 100)  # 0.0035 / 0.0035 = 100% -> alert
    assert len(alerts) == 1 and "100%" in alerts[0]
    with pytest.raises(BudgetExceeded):
        r.route(key, "fast", MSGS, 100)
    assert len(alerts) == 1


def test_circuit_opens_after_threshold_and_recovers(policy, ledger, key):
    clock = {"t": 0.0}
    cb = CircuitBreaker(failure_threshold=2, cooldown_seconds=60, clock=lambda: clock["t"])
    anth = FakeProvider("anthropic", [fail(), fail(), ok("haiku")])
    oai = FakeProvider("openai", [ok("mini")] * 5)
    r = Router(policy, {"anthropic": anth, "openai": oai}, ledger, breaker=cb)

    r.route(key, "fast", MSGS, 100)  # anth fails (1), openai serves
    r.route(key, "fast", MSGS, 100)  # anth fails (2) -> circuit opens, openai serves
    assert cb.state("anthropic") == "open"
    r.route(key, "fast", MSGS, 100)  # anth skipped without a call
    assert len(anth.calls) == 2

    clock["t"] = 61  # cooldown elapsed -> half-open, one probe allowed
    res = r.route(key, "fast", MSGS, 100)
    assert res.provider == "anthropic" and cb.state("anthropic") == "closed"


def test_unconfigured_provider_is_skipped(policy, ledger, key):
    res = Router(policy, {"openai": FakeProvider("openai", [ok("mini")])}, ledger).route(
        key, "fast", MSGS, 100
    )
    assert res.provider == "openai" and res.attempts == ["anthropic: not configured"]


def test_unknown_model_price_is_loud(policy, ledger, key):
    with pytest.raises(ValueError, match="No price"):
        Router(policy, {}, ledger).cost("nope", 1, 1)
