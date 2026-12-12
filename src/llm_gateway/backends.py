"""Pick storage from settings: Postgres and Redis when configured, local fallbacks when not."""

from __future__ import annotations

from dataclasses import dataclass

from llm_gateway.config import Settings
from llm_gateway.ledger import Ledger
from llm_gateway.state import (
    Cache,
    JobQueue,
    MemoryCache,
    MemoryJobQueue,
    MemoryRateLimiter,
    RateLimiter,
    RedisCache,
    RedisJobQueue,
    RedisRateLimiter,
)


def make_ledger(settings: Settings):
    if settings.database_url:
        from llm_gateway.ledger_pg import PostgresLedger

        return PostgresLedger(settings.database_url, pool_size=settings.db_pool_size)
    return Ledger(settings.db_path)


@dataclass
class SharedState:
    limiter: RateLimiter
    cache: Cache
    jobs: JobQueue


def make_state(settings: Settings) -> SharedState:
    if settings.redis_url:
        import redis

        r = redis.Redis.from_url(settings.redis_url)
        return SharedState(
            RedisRateLimiter(r), RedisCache(r), RedisJobQueue(r, settings.job_ttl_seconds)
        )
    return SharedState(MemoryRateLimiter(), MemoryCache(), MemoryJobQueue())
