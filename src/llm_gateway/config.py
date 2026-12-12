from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Route(BaseModel):
    provider: str
    model: str


class Price(BaseModel):
    input: float = Field(ge=0, description="USD per 1M input tokens")
    output: float = Field(ge=0, description="USD per 1M output tokens")


class CircuitBreakerConfig(BaseModel):
    failure_threshold: int = 3
    cooldown_seconds: int = 60


class Limits(BaseModel):
    request_timeout_seconds: float = 30
    circuit_breaker: CircuitBreakerConfig = CircuitBreakerConfig()
    budget_alert_fraction: float = Field(default=0.8, gt=0, lt=1)


class Policy(BaseModel):
    tiers: dict[str, list[Route]]
    prices: dict[str, Price]
    limits: Limits = Limits()

    @classmethod
    def load(cls, path: str | Path = "gateway.yaml") -> Policy:
        return cls.model_validate(yaml.safe_load(Path(path).read_text()))

    def price_for(self, model: str) -> Price:
        try:
            return self.prices[model]
        except KeyError as e:
            raise ValueError(f"No price configured for model '{model}'") from e


class ClientKey(BaseModel):
    name: str
    secret: str
    daily_budget_usd: float = Field(ge=0)
    rpm: int = Field(default=0, ge=0, description="requests per minute; 0 = no limit")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="GATEWAY_", env_file=".env", extra="ignore")

    client_keys: str = "dev:dev-secret:1.00"
    db_path: str = "gateway.sqlite"
    policy_path: str = "gateway.yaml"
    alert_webhook: str = ""
    database_url: str = ""  # postgresql://... -> shared Postgres ledger instead of SQLite
    db_pool_size: int = 10  # Postgres connections per process
    redis_url: str = ""  # redis://... -> shared rate limits, cache and job queue
    cache_ttl_seconds: int = 3600
    job_ttl_seconds: int = 86_400

    def parsed_keys(self) -> dict[str, ClientKey]:
        """name:secret:daily_budget_usd[:requests_per_minute], comma-separated."""
        out: dict[str, ClientKey] = {}
        for item in filter(None, (s.strip() for s in self.client_keys.split(","))):
            name, secret, budget, *rest = item.split(":")
            out[secret] = ClientKey(
                name=name,
                secret=secret,
                daily_budget_usd=float(budget),
                rpm=int(rest[0]) if rest else 0,
            )
        return out
