"""Per-provider circuit breaker: closed (normal) -> open (skip) -> half-open (one trial).

Request handlers run on a thread pool, so every method takes the lock. In half-open exactly
one request is let through as the probe; the rest keep skipping the provider until the probe
reports back. Without that, every request in flight when the cooldown ends would be sent to
a provider that is probably still down, and each would wait out its timeout.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass
class CircuitBreaker:
    failure_threshold: int = 3
    cooldown_seconds: float = 60
    clock: callable = time.monotonic
    _failures: dict[str, int] = field(default_factory=dict)
    _opened_at: dict[str, float] = field(default_factory=dict)
    _probe_at: dict[str, float] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def allows(self, provider: str) -> bool:
        with self._lock:
            opened = self._opened_at.get(provider)
            if opened is None:
                return True
            now = self.clock()
            if now - opened < self.cooldown_seconds:
                return False
            probe = self._probe_at.get(provider)
            if probe is not None and now - probe < self.cooldown_seconds:
                return False  # a probe is already out; wait for its verdict
            self._probe_at[provider] = now  # this caller is the probe
            return True

    def state(self, provider: str) -> str:
        with self._lock:
            opened = self._opened_at.get(provider)
            if opened is None:
                return "closed"
            return "half_open" if self.clock() - opened >= self.cooldown_seconds else "open"

    def record_success(self, provider: str) -> None:
        with self._lock:
            self._failures.pop(provider, None)
            self._opened_at.pop(provider, None)
            self._probe_at.pop(provider, None)

    def record_failure(self, provider: str) -> None:
        with self._lock:
            if self._probe_at.pop(provider, None) is not None:
                self._opened_at[provider] = self.clock()  # failed probe: open again
                return
            n = self._failures.get(provider, 0) + 1
            self._failures[provider] = n
            if n >= self.failure_threshold and provider not in self._opened_at:
                self._opened_at[provider] = self.clock()
