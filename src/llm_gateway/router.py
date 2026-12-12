"""The routing core, independent of HTTP so it can be tested with fake providers."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from llm_gateway.circuit import CircuitBreaker
from llm_gateway.config import ClientKey, Policy
from llm_gateway.ledger import Ledger, LogEntry
from llm_gateway.providers import Completion, Message, Provider, ProviderError

log = logging.getLogger("gateway")


@dataclass
class RouteResult:
    completion: Completion
    provider: str
    cost_usd: float
    fallback_used: bool
    attempts: list[str]


class BudgetExceeded(Exception):
    pass


class NoRouteAvailable(Exception):
    def __init__(self, attempts: list[str]):
        super().__init__("; ".join(attempts) or "no providers configured for tier")
        self.attempts = attempts


class Router:
    def __init__(
        self,
        policy: Policy,
        providers: dict[str, Provider],
        ledger: Ledger,
        breaker: CircuitBreaker | None = None,
        alert: callable | None = None,
    ):
        self.policy = policy
        self.providers = providers
        self.ledger = ledger
        cb = policy.limits.circuit_breaker
        self.breaker = breaker or CircuitBreaker(cb.failure_threshold, cb.cooldown_seconds)
        self.alert = alert or (lambda msg: log.warning(msg))
        self._alerted: set[tuple[str, str]] = set()

    def cost(self, model: str, input_tokens: int, output_tokens: int) -> float:
        p = self.policy.price_for(model)
        return round((input_tokens * p.input + output_tokens * p.output) / 1_000_000, 6)

    def _estimate(self, tier: str, messages: list[Message], max_tokens: int) -> float:
        """Roughly what this request could cost: the tier's first priced model, about four
        characters per input token, and the full output allowance."""
        input_tokens = sum(len(m.content) for m in messages) // 4 + 1
        for r in self.policy.tiers[tier]:
            if r.model in self.policy.prices:
                return self.cost(r.model, input_tokens, max_tokens)
        return 0.0

    def _reserve_budget(
        self, key: ClientKey, tier: str, messages: list[Message], max_tokens: int
    ) -> int | None:
        """Hold budget for this request before any provider is called. Counting requests
        still in flight is what stops a burst of simultaneous requests all seeing the same
        "under budget" figure and all going through."""
        if not key.daily_budget_usd:
            return None
        hold_s = self.policy.limits.request_timeout_seconds * len(self.policy.tiers[tier]) + 30
        reservation = self.ledger.reserve(
            key.name, key.daily_budget_usd, self._estimate(tier, messages, max_tokens), hold_s
        )
        if reservation is None:
            spent = self.ledger.spend_today(key.name)
            self.ledger.log(
                LogEntry(key.name, tier, None, None, 0, 0, 0, 0, "budget_exceeded", False)
            )
            in_flight = "" if spent >= key.daily_budget_usd else ", the rest is held in flight"
            raise BudgetExceeded(
                f"{key.name} has spent ${spent:.4f} of ${key.daily_budget_usd:.2f} today{in_flight}"
            )
        return reservation

    def _maybe_alert(self, key: ClientKey) -> None:
        if not key.daily_budget_usd:
            return
        spent = self.ledger.spend_today(key.name)
        frac = spent / key.daily_budget_usd
        day = self.ledger._now()[1]
        if (
            frac >= self.policy.limits.budget_alert_fraction
            and (key.name, day) not in self._alerted
        ):
            self._alerted.add((key.name, day))
            self.alert(
                f"Budget alert: {key.name} at {frac:.0%} of daily ${key.daily_budget_usd:.4f}"
            )

    def route(
        self, key: ClientKey, tier: str, messages: list[Message], max_tokens: int
    ) -> RouteResult:
        if tier not in self.policy.tiers:
            raise ValueError(f"Unknown tier '{tier}'")
        reservation = self._reserve_budget(key, tier, messages, max_tokens)
        try:
            return self._route(key, tier, messages, max_tokens, reservation)
        except BaseException:
            if reservation is not None:
                self.ledger.release(reservation)
            raise

    def _route(
        self,
        key: ClientKey,
        tier: str,
        messages: list[Message],
        max_tokens: int,
        reservation: int | None,
    ) -> RouteResult:
        attempts: list[str] = []
        timeout = self.policy.limits.request_timeout_seconds
        for i, r in enumerate(self.policy.tiers[tier]):
            provider = self.providers.get(r.provider)
            if provider is None:
                attempts.append(f"{r.provider}: not configured")
                continue
            if not self.breaker.allows(r.provider):
                attempts.append(f"{r.provider}: circuit open")
                continue
            try:
                c = provider.complete(r.model, messages, max_tokens, timeout)
            except ProviderError as e:
                self.breaker.record_failure(r.provider)
                attempts.append(f"{r.provider}/{r.model}: {e}")
                if not e.retriable:
                    break
                continue
            self.breaker.record_success(r.provider)
            cost = self.cost(r.model, c.input_tokens, c.output_tokens)
            # one transaction: log the call, add its cost to the day, drop the hold
            self.ledger.log(
                LogEntry(
                    key.name,
                    tier,
                    r.provider,
                    r.model,
                    c.input_tokens,
                    c.output_tokens,
                    cost,
                    c.latency_ms,
                    "ok",
                    fallback_used=i > 0,
                ),
                reservation=reservation,
            )
            self._maybe_alert(key)
            return RouteResult(c, r.provider, cost, fallback_used=i > 0, attempts=attempts)

        self.ledger.log(
            LogEntry(
                key.name, tier, None, None, 0, 0, 0, 0, "no_route", False, error="; ".join(attempts)
            ),
            reservation=reservation,
        )
        raise NoRouteAvailable(attempts)
