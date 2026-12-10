"""Shared state that has to be the same on every replica: rate limits, the response cache and
the job queue. Each has an in-memory version (one process, tests, local dev) and a Redis
version (several replicas plus workers).
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Protocol

# ---- rate limiting ----------------------------------------------------------------------


@dataclass
class RateDecision:
    allowed: bool
    remaining: int
    reset_s: int


class RateLimiter(Protocol):
    backend: str

    def hit(self, client: str, limit: int) -> RateDecision: ...


def _window(now: float) -> tuple[int, int]:
    """Fixed one-minute windows: (window number, seconds until it resets)."""
    w = int(now // 60)
    return w, 60 - int(now % 60)


class MemoryRateLimiter:
    backend = "memory"

    def __init__(self, clock=time.time):
        self.clock = clock
        self.counts: dict[tuple[str, int], int] = {}
        self.lock = threading.Lock()

    def hit(self, client: str, limit: int) -> RateDecision:
        w, reset = _window(self.clock())
        with self.lock:
            n = self.counts.get((client, w), 0) + 1
            self.counts[(client, w)] = n
        return RateDecision(n <= limit, max(0, limit - n), reset)


class RedisRateLimiter:
    backend = "redis"

    def __init__(self, redis, clock=time.time):
        self.r = redis
        self.clock = clock

    def hit(self, client: str, limit: int) -> RateDecision:
        w, reset = _window(self.clock())
        key = f"gw:rl:{client}:{w}"
        pipe = self.r.pipeline()
        pipe.incr(key)
        pipe.expire(key, 120)
        n, _ = pipe.execute()
        return RateDecision(n <= limit, max(0, limit - n), reset)


# ---- response cache ---------------------------------------------------------------------


def cache_key(client: str, tier: str, messages: list[dict], max_tokens: int) -> str:
    """Keyed by client as well as content: one tenant must never be served another's answer."""
    raw = json.dumps([client, tier, messages, max_tokens], sort_keys=True)
    return "gw:cache:" + hashlib.sha256(raw.encode()).hexdigest()


class Cache(Protocol):
    backend: str

    def get(self, key: str) -> dict | None: ...
    def set(self, key: str, value: dict, ttl_s: int) -> None: ...


class MemoryCache:
    backend = "memory"

    def __init__(self, clock=time.time):
        self.clock = clock
        self.items: dict[str, tuple[float, dict]] = {}

    def get(self, key: str) -> dict | None:
        hit = self.items.get(key)
        if hit is None or hit[0] < self.clock():
            return None
        return hit[1]

    def set(self, key: str, value: dict, ttl_s: int) -> None:
        self.items[key] = (self.clock() + ttl_s, value)


class RedisCache:
    backend = "redis"

    def __init__(self, redis):
        self.r = redis

    def get(self, key: str) -> dict | None:
        raw = self.r.get(key)
        return json.loads(raw) if raw else None

    def set(self, key: str, value: dict, ttl_s: int) -> None:
        self.r.set(key, json.dumps(value), ex=ttl_s)


# ---- job queue --------------------------------------------------------------------------


class JobQueue(Protocol):
    backend: str

    def enqueue(self, client: str, request: dict) -> str: ...
    def pop(self, timeout_s: float = 0) -> dict | None: ...
    def get(self, job_id: str) -> dict | None: ...
    def update(self, job_id: str, **fields) -> None: ...


def _new_job(client: str, request: dict) -> dict:
    return {
        "id": uuid.uuid4().hex,
        "client": client,
        "status": "queued",
        "request": request,
        "created": time.time(),
    }


class MemoryJobQueue:
    backend = "memory"

    def __init__(self):
        self.pending: deque[str] = deque()
        self.jobs: dict[str, dict] = {}
        self.lock = threading.Lock()

    def enqueue(self, client: str, request: dict) -> str:
        job = _new_job(client, request)
        with self.lock:
            self.jobs[job["id"]] = job
            self.pending.append(job["id"])
        return job["id"]

    def pop(self, timeout_s: float = 0) -> dict | None:
        with self.lock:
            if not self.pending:
                return None
            job = self.jobs[self.pending.popleft()]
            job["status"] = "running"
            return dict(job)

    def get(self, job_id: str) -> dict | None:
        job = self.jobs.get(job_id)
        return dict(job) if job else None

    def update(self, job_id: str, **fields) -> None:
        with self.lock:
            self.jobs[job_id].update(fields)


class RedisJobQueue:
    """Job bodies live in their own keys with a TTL; the queue holds only ids. BRPOP hands
    each id to exactly one worker."""

    backend = "redis"
    QUEUE = "gw:jobs:queue"

    def __init__(self, redis, ttl_s: int = 86_400):
        self.r = redis
        self.ttl_s = ttl_s

    def _key(self, job_id: str) -> str:
        return f"gw:job:{job_id}"

    def enqueue(self, client: str, request: dict) -> str:
        job = _new_job(client, request)
        pipe = self.r.pipeline()
        pipe.set(self._key(job["id"]), json.dumps(job), ex=self.ttl_s)
        pipe.lpush(self.QUEUE, job["id"])
        pipe.execute()
        return job["id"]

    def pop(self, timeout_s: float = 0) -> dict | None:
        got = (
            self.r.brpop([self.QUEUE], timeout=timeout_s)
            if timeout_s
            else (self.r.rpop(self.QUEUE))
        )
        if not got:
            return None
        job_id = got[1] if isinstance(got, list | tuple) else got
        job_id = job_id.decode() if isinstance(job_id, bytes) else job_id
        self.update(job_id, status="running")
        return self.get(job_id)

    def get(self, job_id: str) -> dict | None:
        raw = self.r.get(self._key(job_id))
        return json.loads(raw) if raw else None

    def update(self, job_id: str, **fields) -> None:
        job = self.get(job_id) or {"id": job_id}
        job.update(fields)
        self.r.set(self._key(job_id), json.dumps(job), ex=self.ttl_s)
