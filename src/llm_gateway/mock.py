"""Mock providers for load tests and demos: no API keys, no spend, a fixed simulated latency.

    GATEWAY_MOCK_PROVIDERS=anthropic:50,openai:80     name:latency_ms, comma-separated
    GATEWAY_MOCK_FAIL_DIR=/tmp/gw-fail                touch <dir>/<name> to make one fail

The failure switch is a file so that a test can take a provider down for every replica and
worker process at the same moment, which is what a real outage looks like.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from llm_gateway.providers import Completion, Message, ProviderError

OUTPUT_TOKENS = 500  # capped by the request's max_tokens, as a real model would be


class MockProvider:
    def __init__(self, name: str, latency_ms: int, fail_dir: str = ""):
        self.name = name
        self.latency_s = latency_ms / 1000
        self.fail_flag = Path(fail_dir) / name if fail_dir else None

    def complete(
        self, model: str, messages: list[Message], max_tokens: int, timeout: float
    ) -> Completion:
        if self.fail_flag is not None and self.fail_flag.exists():
            raise ProviderError(f"{self.name} is down (simulated)", retriable=True)
        t0 = time.perf_counter()
        time.sleep(self.latency_s)
        return Completion(
            text=f"mock reply from {self.name}/{model}",
            model=model,
            input_tokens=sum(len(m.content) for m in messages) // 4 + 1,
            output_tokens=min(max_tokens, OUTPUT_TOKENS),
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )


def build_mock_providers(spec: str) -> dict[str, MockProvider]:
    fail_dir = os.getenv("GATEWAY_MOCK_FAIL_DIR", "")
    out: dict[str, MockProvider] = {}
    for item in filter(None, (s.strip() for s in spec.split(","))):
        name, _, latency = item.partition(":")
        out[name] = MockProvider(name, int(latency or 50), fail_dir)
    return out
