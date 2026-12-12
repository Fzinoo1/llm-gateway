"""Provider adapters. Each turns a list of chat messages into a Completion or raises
ProviderError(retriable=...). Keeping the surface this small is what makes fallback simple."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass
from typing import Protocol


@dataclass
class Message:
    role: str  # system | user | assistant
    content: str


@dataclass
class Completion:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: int


class ProviderError(Exception):
    def __init__(self, message: str, retriable: bool):
        super().__init__(message)
        self.retriable = retriable


class Provider(Protocol):
    name: str

    def complete(
        self, model: str, messages: list[Message], max_tokens: int, timeout: float
    ) -> Completion: ...


def _split_system(messages: list[Message]) -> tuple[str, list[Message]]:
    system = "\n".join(m.content for m in messages if m.role == "system")
    return system, [m for m in messages if m.role != "system"]


class AnthropicProvider:
    name = "anthropic"

    def __init__(self) -> None:
        from anthropic import Anthropic

        self.client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    def complete(
        self, model: str, messages: list[Message], max_tokens: int, timeout: float
    ) -> Completion:
        import anthropic

        system, rest = _split_system(messages)
        t0 = time.perf_counter()
        try:
            r = self.client.with_options(timeout=timeout).messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system or anthropic.NOT_GIVEN,
                messages=[{"role": m.role, "content": m.content} for m in rest],
            )
        except (
            anthropic.RateLimitError,
            anthropic.APIConnectionError,
            anthropic.APITimeoutError,
        ) as e:
            raise ProviderError(str(e), retriable=True) from e
        except anthropic.APIStatusError as e:
            raise ProviderError(str(e), retriable=e.status_code >= 500) from e
        text = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        return Completion(
            text=text,
            model=r.model,
            input_tokens=r.usage.input_tokens,
            output_tokens=r.usage.output_tokens,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )


class OpenAIProvider:
    name = "openai"

    def __init__(self) -> None:
        from openai import OpenAI

        self.client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

    def complete(
        self, model: str, messages: list[Message], max_tokens: int, timeout: float
    ) -> Completion:
        import openai

        t0 = time.perf_counter()
        try:
            r = self.client.with_options(timeout=timeout).chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                messages=[{"role": m.role, "content": m.content} for m in messages],
            )
        except (openai.RateLimitError, openai.APIConnectionError, openai.APITimeoutError) as e:
            raise ProviderError(str(e), retriable=True) from e
        except openai.APIStatusError as e:
            raise ProviderError(str(e), retriable=e.status_code >= 500) from e
        return Completion(
            text=r.choices[0].message.content or "",
            model=r.model,
            input_tokens=r.usage.prompt_tokens if r.usage else 0,
            output_tokens=r.usage.completion_tokens if r.usage else 0,
            latency_ms=int((time.perf_counter() - t0) * 1000),
        )


def build_providers() -> dict[str, Provider]:
    """Only construct providers whose credentials are present. GATEWAY_MOCK_PROVIDERS swaps
    in mock providers instead, for load tests and demos that must not spend money."""
    mock = os.getenv("GATEWAY_MOCK_PROVIDERS")
    if mock:
        from llm_gateway.mock import build_mock_providers

        return dict(build_mock_providers(mock))
    out: dict[str, Provider] = {}
    if os.getenv("ANTHROPIC_API_KEY"):
        out["anthropic"] = AnthropicProvider()
    if os.getenv("OPENAI_API_KEY"):
        out["openai"] = OpenAIProvider()
    return out
