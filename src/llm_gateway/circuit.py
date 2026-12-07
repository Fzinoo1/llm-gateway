"""Per-provider circuit breaker: closed (normal) -> open (skip) -> half-open (one trial)."""

from __future__ import annotations

import time
from dataclasses import dataclass, field


@dataclass
class CircuitBreaker:
    failure_threshold: int = 3
    cooldown_seconds: float = 60
    clock: callable = time.monotonic
    _failures: dict[str, int] = field(default_factory=dict)
    _opened_at: dict[str, float] = field(default_factory=dict)

    def allows(self, provider: str) -> bool:
        opened = self._opened_at.get(provider)
        if opened is None:
            return True
        if self.clock() - opened >= self.cooldown_seconds:
            return True  # half-open: let one request through to probe
        return False

    def state(self, provider: str) -> str:
        if provider not in self._opened_at:
            return "closed"
        return "half_open" if self.allows(provider) else "open"

    def record_success(self, provider: str) -> None:
        self._failures.pop(provider, None)
        self._opened_at.pop(provider, None)

    def record_failure(self, provider: str) -> None:
        n = self._failures.get(provider, 0) + 1
        self._failures[provider] = n
        if n >= self.failure_threshold:
            self._opened_at[provider] = self.clock()
