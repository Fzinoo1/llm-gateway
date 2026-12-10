"""HTTP surface."""

from __future__ import annotations

import json
import logging
import urllib.request
from typing import Literal

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel, Field

from llm_gateway.backends import SharedState, make_ledger, make_state
from llm_gateway.config import ClientKey, Policy, Settings
from llm_gateway.ledger import LogEntry
from llm_gateway.providers import Message, Provider, build_providers
from llm_gateway.router import BudgetExceeded, NoRouteAvailable, Router
from llm_gateway.state import cache_key

load_dotenv()  # provider keys live in .env locally; in Kubernetes they come from the Secret
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

REQUESTS = Counter(
    "gateway_requests_total",
    "Requests by client, tier, provider, status",
    ["client", "tier", "provider", "status"],
)
COST = Counter("gateway_cost_usd_total", "Spend in USD by client and model", ["client", "model"])
TOKENS = Counter("gateway_tokens_total", "Tokens by model and direction", ["model", "direction"])
CACHE = Counter("gateway_cache_total", "Response cache lookups", ["result"])
RATE_LIMITED = Counter("gateway_rate_limited_total", "Requests refused by rate limit", ["client"])
LATENCY = Histogram(
    "gateway_latency_seconds",
    "Provider latency",
    ["provider", "model"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
)


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(min_length=1, max_length=50_000)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1)
    tier: Literal["fast", "smart"] = "fast"
    max_tokens: int = Field(default=512, ge=1, le=8192)
    cache: bool = Field(default=False, description="serve an identical earlier answer if cached")


class Usage(BaseModel):
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ChatResponse(BaseModel):
    text: str
    provider: str
    model: str
    tier: str
    usage: Usage
    latency_ms: int
    fallback_used: bool
    attempts: list[str]
    cached: bool = False


def _webhook_alert(url: str):
    def send(msg: str) -> None:
        logging.getLogger("gateway").warning(msg)
        if not url:
            return
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps({"text": msg}).encode(),
                headers={"content-type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=5)  # noqa: S310 (operator-configured URL)
        except Exception as e:  # alerting must never break a request
            logging.getLogger("gateway").error("alert webhook failed: %s", e)

    return send


def create_app(
    settings: Settings | None = None,
    policy: Policy | None = None,
    providers: dict[str, Provider] | None = None,
    ledger=None,
    state: SharedState | None = None,
) -> FastAPI:
    settings = settings or Settings()
    policy = policy or Policy.load(settings.policy_path)
    providers = providers if providers is not None else build_providers()
    ledger = ledger or make_ledger(settings)
    state = state or make_state(settings)
    router = Router(policy, providers, ledger, alert=_webhook_alert(settings.alert_webhook))
    keys = settings.parsed_keys()

    app = FastAPI(title="LLM gateway", version="0.1.0")
    app.state.router = router
    app.state.shared = state

    def auth(x_api_key: str = Header(default="")) -> ClientKey:
        key = keys.get(x_api_key)
        if key is None:
            raise HTTPException(401, "invalid or missing X-API-Key")
        return key

    def limited(key: ClientKey = Depends(auth)) -> ClientKey:  # noqa: B008
        """Per-key requests per minute, counted across every replica when Redis is used."""
        if key.rpm:
            d = state.limiter.hit(key.name, key.rpm)
            if not d.allowed:
                RATE_LIMITED.labels(key.name).inc()
                raise HTTPException(
                    429,
                    f"rate limit of {key.rpm} requests per minute reached",
                    headers={"Retry-After": str(d.reset_s), "X-RateLimit-Remaining": "0"},
                )
        return key

    @app.get("/health")
    def health() -> dict:
        return {
            "status": "ok",
            "providers": sorted(providers),
            "circuits": {p: router.breaker.state(p) for p in providers},
            "storage": {
                "ledger": ledger.backend,
                "rate_limit": state.limiter.backend,
                "cache": state.cache.backend,
                "jobs": state.jobs.backend,
            },
        }

    @app.get("/metrics")
    def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.post("/v1/chat", response_model=ChatResponse)
    def chat(req: ChatRequest, key: ClientKey = Depends(limited)) -> ChatResponse:  # noqa: B008
        messages = [Message(m.role, m.content) for m in req.messages]
        ck = None
        if req.cache:
            ck = cache_key(
                key.name, req.tier, [m.model_dump() for m in req.messages], req.max_tokens
            )
            hit = state.cache.get(ck)
            CACHE.labels("hit" if hit else "miss").inc()
            if hit:
                ledger.log(
                    LogEntry(
                        key.name,
                        req.tier,
                        hit["provider"],
                        hit["model"],
                        0,
                        0,
                        0,
                        0,
                        "cache_hit",
                        False,
                    )
                )
                return ChatResponse(
                    **{**hit, "usage": Usage(input_tokens=0, output_tokens=0, cost_usd=0.0)},
                    cached=True,
                )
        try:
            r = router.route(key, req.tier, messages, req.max_tokens)
        except BudgetExceeded as e:
            REQUESTS.labels(key.name, req.tier, "none", "budget_exceeded").inc()
            raise HTTPException(402, str(e)) from e
        except NoRouteAvailable as e:
            REQUESTS.labels(key.name, req.tier, "none", "no_route").inc()
            raise HTTPException(
                503, {"error": "no provider available", "attempts": e.attempts}
            ) from e
        c = r.completion
        REQUESTS.labels(key.name, req.tier, r.provider, "ok").inc()
        COST.labels(key.name, c.model).inc(r.cost_usd)
        TOKENS.labels(c.model, "input").inc(c.input_tokens)
        TOKENS.labels(c.model, "output").inc(c.output_tokens)
        LATENCY.labels(r.provider, c.model).observe(c.latency_ms / 1000)
        resp = ChatResponse(
            text=c.text,
            provider=r.provider,
            model=c.model,
            tier=req.tier,
            usage=Usage(
                input_tokens=c.input_tokens, output_tokens=c.output_tokens, cost_usd=r.cost_usd
            ),
            latency_ms=c.latency_ms,
            fallback_used=r.fallback_used,
            attempts=r.attempts,
        )
        if ck:
            state.cache.set(ck, resp.model_dump(exclude={"cached"}), settings.cache_ttl_seconds)
        return resp

    @app.post("/v1/jobs", status_code=202)
    def submit_job(req: ChatRequest, key: ClientKey = Depends(limited)) -> dict:  # noqa: B008
        """Queue a request for a worker; poll /v1/jobs/{id} for the result."""
        job_id = state.jobs.enqueue(key.name, req.model_dump(exclude={"cache"}))
        return {"job_id": job_id, "status": "queued"}

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, key: ClientKey = Depends(auth)) -> dict:  # noqa: B008
        job = state.jobs.get(job_id)
        if job is None or job["client"] != key.name:  # another client's job is "not found"
            return JSONResponse({"detail": "job not found"}, status_code=404)
        return {k: v for k, v in job.items() if k != "client"}

    @app.get("/v1/usage")
    def usage(key: ClientKey = Depends(auth)) -> dict:  # noqa: B008
        spent = ledger.spend_today(key.name)
        return {
            "client": key.name,
            "spent_today_usd": round(spent, 6),
            "daily_budget_usd": key.daily_budget_usd,
            "remaining_usd": round(max(0.0, key.daily_budget_usd - spent), 6),
            **ledger.summary_today(key.name),
        }

    return app


app = create_app()
