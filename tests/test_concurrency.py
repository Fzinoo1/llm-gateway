"""What goes wrong when requests arrive together rather than one after another. Each of
these was found by the load test in loadtest/ before it had a unit test."""

import threading
import time

import pytest

from llm_gateway.circuit import CircuitBreaker
from llm_gateway.config import ClientKey
from llm_gateway.ledger import Ledger
from llm_gateway.mock import build_mock_providers
from llm_gateway.providers import Completion, Message, ProviderError
from llm_gateway.router import BudgetExceeded, NoRouteAvailable, Router
from tests.conftest import MSGS, FakeProvider, fail

MAX_TOKENS = 500


class SlowProvider:
    """Takes long enough that a burst of requests are all in flight at once."""

    name = "anthropic"

    def __init__(self, seconds: float = 0.05):
        self.seconds = seconds

    def complete(self, model: str, messages: list[Message], max_tokens: int, timeout: float):
        time.sleep(self.seconds)
        return Completion("ok", model, input_tokens=1, output_tokens=max_tokens, latency_ms=50)


def burst(routers: list[Router], key: ClientKey, n: int) -> int:
    """Send n requests at the same moment, spread over the routers. Returns how many ran."""
    served = []
    start = threading.Barrier(n)

    def one(i: int) -> None:
        start.wait()
        try:
            routers[i % len(routers)].route(key, "fast", MSGS, MAX_TOKENS)
            served.append(i)
        except BudgetExceeded:
            pass

    threads = [threading.Thread(target=one, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return len(served)


def one_at_a_time(router: Router, key: ClientKey, n: int) -> int:
    served = 0
    for _ in range(n):
        try:
            router.route(key, "fast", MSGS, MAX_TOKENS)
            served += 1
        except BudgetExceeded:
            pass
    return served


def test_a_burst_gets_no_more_through_than_the_same_requests_in_a_queue(policy, key):
    """$0.01 budget, about $0.0025 a call. One at a time, four calls run and the fifth is
    refused. Twenty at once must get the same four, not twenty."""
    fair = one_at_a_time(Router(policy, {"anthropic": SlowProvider(0)}, Ledger()), key, 20)
    assert fair == 4

    ledger = Ledger()
    served = burst([Router(policy, {"anthropic": SlowProvider()}, ledger)], key, 20)
    assert served == fair
    assert ledger.spend_today(key.name) == pytest.approx(fair * 0.002501)


def test_budget_hold_is_released_when_every_provider_fails(policy, ledger, key):
    providers = {
        "anthropic": FakeProvider("anthropic", [fail()]),
        "openai": FakeProvider("openai", [fail()]),
    }
    with pytest.raises(NoRouteAvailable):
        Router(policy, providers, ledger).route(key, "fast", MSGS, MAX_TOKENS)
    held = ledger.conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0]
    assert held == 0 and ledger.spend_today(key.name) == 0


def test_budget_hold_is_released_when_a_provider_raises_something_unexpected(policy, ledger, key):
    providers = {"anthropic": FakeProvider("anthropic", [RuntimeError("bug in an adapter")])}
    with pytest.raises(RuntimeError):
        Router(policy, providers, ledger).route(key, "fast", MSGS, MAX_TOKENS)
    assert ledger.conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_an_expired_hold_does_not_block_budget(ledger):
    assert ledger.reserve("c", budget_usd=0.01, amount_usd=0.01, ttl_s=60) is not None
    assert ledger.reserve("c", budget_usd=0.01, amount_usd=0.01, ttl_s=60) is None  # fully held
    stale = Ledger()
    assert stale.reserve("c", budget_usd=0.01, amount_usd=0.01, ttl_s=-1) is not None  # crashed
    assert stale.reserve("c", budget_usd=0.01, amount_usd=0.01, ttl_s=60) is not None


def test_a_key_with_no_budget_is_never_held(policy, ledger):
    key = ClientKey(name="free", secret="s", daily_budget_usd=0)
    Router(policy, {"anthropic": SlowProvider(0)}, ledger).route(key, "fast", MSGS, MAX_TOKENS)
    assert ledger.conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 0


def test_half_open_lets_exactly_one_probe_through():
    now = [0.0]
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10, clock=lambda: now[0])
    cb.record_failure("p")
    assert not cb.allows("p")
    now[0] = 11
    assert cb.state("p") == "half_open"

    allowed = []
    start = threading.Barrier(16)

    def ask() -> None:
        start.wait()
        allowed.append(cb.allows("p"))

    threads = [threading.Thread(target=ask) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 1  # the other fifteen keep using the fallback

    cb.record_failure("p")  # the probe failed: open for another full cooldown
    assert cb.state("p") == "open" and not cb.allows("p")
    now[0] = 22
    assert cb.allows("p")
    cb.record_success("p")  # the probe worked: closed for everyone
    assert cb.state("p") == "closed" and cb.allows("p") and cb.allows("p")


def test_mock_providers_cost_nothing_and_can_be_taken_down(tmp_path, monkeypatch):
    monkeypatch.setenv("GATEWAY_MOCK_FAIL_DIR", str(tmp_path))
    mocks = build_mock_providers("anthropic:0,openai:0")
    assert sorted(mocks) == ["anthropic", "openai"]
    c = mocks["anthropic"].complete("m", MSGS, max_tokens=100, timeout=1)
    assert c.output_tokens == 100 and c.input_tokens == 1
    (tmp_path / "anthropic").touch()
    with pytest.raises(ProviderError) as e:
        mocks["anthropic"].complete("m", MSGS, max_tokens=100, timeout=1)
    assert e.value.retriable
    assert mocks["openai"].complete("m", MSGS, max_tokens=100, timeout=1).text
