from __future__ import annotations

import pytest

from llm_gateway.config import ClientKey, Policy, Price, Route
from llm_gateway.ledger import Ledger
from llm_gateway.providers import Completion, Message, ProviderError


class FakeProvider:
    """Scripted provider: each call pops the next outcome (a Completion or an exception)."""

    def __init__(self, name: str, outcomes: list):
        self.name = name
        self.outcomes = list(outcomes)
        self.calls: list[tuple[str, int]] = []

    def complete(
        self, model: str, messages: list[Message], max_tokens: int, timeout: float
    ) -> Completion:
        self.calls.append((model, max_tokens))
        out = self.outcomes.pop(0) if self.outcomes else ok(model)
        if isinstance(out, Exception):
            raise out
        return out


def ok(model: str = "m", inp: int = 1000, out: int = 500) -> Completion:
    return Completion(
        text=f"hello from {model}", model=model, input_tokens=inp, output_tokens=out, latency_ms=42
    )


def fail(retriable: bool = True) -> ProviderError:
    return ProviderError("boom", retriable=retriable)


@pytest.fixture
def policy() -> Policy:
    return Policy(
        tiers={
            "fast": [
                Route(provider="anthropic", model="haiku"),
                Route(provider="openai", model="mini"),
            ],
            "smart": [
                Route(provider="anthropic", model="sonnet"),
                Route(provider="openai", model="4o"),
            ],
        },
        prices={
            "haiku": Price(input=1.0, output=5.0),
            "mini": Price(input=0.15, output=0.60),
            "sonnet": Price(input=3.0, output=15.0),
            "4o": Price(input=2.5, output=10.0),
        },
    )


@pytest.fixture
def ledger() -> Ledger:
    return Ledger(":memory:")


@pytest.fixture
def key() -> ClientKey:
    return ClientKey(name="team-a", secret="s", daily_budget_usd=0.01)


MSGS = [Message("user", "hi")]
