# LLM gateway

A small model gateway that sits between your applications and the LLM providers. Apps ask
for a **tier** ("fast" or "smart"), not a vendor; the gateway picks the provider, falls back
when one is down, prices every call from a config file, enforces a daily budget per client
key across every replica (Postgres), rate-limits and caches through Redis, runs long requests
on a job queue with separate workers, and exposes usage and Prometheus metrics. Ships as a
non-root container with Kubernetes manifests, and CI deploys the whole stack to a real kind
cluster on every push.

![CI](https://github.com/fzinoo1/llm-gateway/actions/workflows/ci.yml/badge.svg)

```
app ──X-API-Key──▶ /v1/chat {tier: smart}
                      │
                      ├─ rate limit (Redis, per key per minute, all replicas) ──▶ 429
                      ├─ cache (Redis, opt-in, per client)  ──▶ free repeat answer
                      ├─ budget check (Postgres ledger, shared)  ──▶ 402 if exhausted
                      ├─ tier "smart": [anthropic/claude-sonnet-5-5, openai/gpt-4o]
                      │     circuit breaker per provider · timeout · fallback on retriable error
                      ├─ price = tokens × config rate  ──▶ ledger + Prometheus
                      └─ 80% budget ──▶ alert (log + optional Slack webhook)

app ──▶ /v1/jobs ──▶ Redis queue ──▶ worker(s) ──▶ same router, same ledger ──▶ /v1/jobs/{id}
```

## Why this exists

Once more than one team calls more than one model, three things go wrong at once: nobody
knows what it costs, one provider's outage takes every product down, and swapping models
means a code change in every app. A gateway is the standard answer. This one is small enough
to read in twenty minutes and has the parts that matter in production: pricing in config,
hard budgets, fallback with a circuit breaker, structured logs, metrics, health probes, and a
container that drops privileges.

## Run it

```bash
cp .env.example .env            # add ANTHROPIC_API_KEY and/or OPENAI_API_KEY, set client keys
pip install -e ".[dev]" && uvicorn llm_gateway.app:app --port 8080
# or: docker compose up --build

curl -s localhost:8080/v1/chat -H 'X-API-Key: change-me-1' -H 'content-type: application/json' \
  -d '{"tier":"fast","messages":[{"role":"user","content":"One line on circuit breakers."}]}' | jq
# {
#   "text": "...", "provider": "anthropic", "model": "claude-haiku-5-5", "tier": "fast",
#   "usage": {"input_tokens": 17, "output_tokens": 31, "cost_usd": 0.000172},
#   "latency_ms": 640, "fallback_used": false, "attempts": []
# }

curl -s localhost:8080/v1/usage -H 'X-API-Key: change-me-1' | jq   # spend today, budget, per model
curl -s localhost:8080/metrics | grep gateway_                        # Prometheus
```

### The full stack: Postgres, Redis and a worker

```bash
docker compose up --build      # gateway, worker, Postgres, Redis
curl -s localhost:8080/health | jq .storage
# {"ledger": "postgres", "rate_limit": "redis", "cache": "redis", "jobs": "redis"}

# long or bulk work: queue it, get an id straight back, poll for the result
curl -s localhost:8080/v1/jobs -H 'X-API-Key: change-me-1' -H 'content-type: application/json' \
  -d '{"tier":"smart","messages":[{"role":"user","content":"Summarise ..."}]}'
# {"job_id": "5a52d8...", "status": "queued"}
curl -s localhost:8080/v1/jobs/5a52d8... -H 'X-API-Key: change-me-1' | jq .status   # done
```

Without `GATEWAY_DATABASE_URL` and `GATEWAY_REDIS_URL` the gateway falls back to SQLite and
in-memory state, so one process on a laptop still works with nothing else installed.

### Why Postgres: a budget bug in the two-replica deployment

The Kubernetes deployment runs two replicas. Before this change each kept its own SQLite
ledger, so each saw only the spend that came through it. With a load balancer alternating
between them, a client with a $0.01 daily budget got **six** $0.0035 calls through, $0.021 in
total, before both replicas refused. `tests/test_shared_state.py` reproduces it. With the
Postgres ledger every replica reads one table and the fourth call is refused wherever it
lands (`tests/test_integration.py`, run in CI against a real Postgres).

### On Kubernetes (local, kind)

```bash
make image kind-up
kubectl apply -f k8s/namespace.yaml
kubectl -n llm-gateway create secret generic gateway-secrets \
  --from-literal=ANTHROPIC_API_KEY=sk-ant-... --from-literal=GATEWAY_CLIENT_KEYS='team-a:change-me:5.00:60' \
  --from-literal=POSTGRES_PASSWORD=change-me \
  --from-literal=GATEWAY_DATABASE_URL=postgresql://gateway:change-me@postgres:5432/gateway
make kind-deploy          # applies k8s/, waits for rollout, port-forwards 8080
```

The CI workflow does this on every push: runs the tests against real Postgres and Redis
service containers, builds the image, smoke-tests it alone (health 200, chat a clean 503 with
no provider keys), brings up the full Compose stack and sends a job through the worker, then
loads the image into a kind cluster, deploys Postgres, Redis, two API replicas and a worker,
and sends a job through the Service to the worker.

## Design decisions

| Decision | Why |
|---|---|
| **Apps request a tier, not a model.** | Model names change monthly. Tiers do not. Re-routing "smart" to a new model is a config change with no app deploy. |
| **Prices live in `gateway.yaml`.** | Finance can update rates without a release. An unknown model raises loudly rather than pricing at zero. |
| **Fallback only on retriable errors.** | A 429, timeout or 5xx tries the next provider. A 400 is the caller's fault and is not retried elsewhere, which would double the bill for the same bad request. |
| **Circuit breaker per provider.** | After N consecutive failures the provider is skipped for a cooldown, then one probe request is allowed through. Stops a dead provider adding its full timeout to every request. |
| **Hard budget check before the call, alert after.** | A request that would start past the budget never reaches a provider (402). At 80% an alert fires once per key per day. |
| **Postgres for money, Redis for everything that can expire.** | Spend must be exact and durable, so it is a table. Rate-limit counters, cached answers and job bodies are fine to lose and need TTLs, so they are Redis keys. Both sit behind small interfaces with local fallbacks. |
| **Rate limits per key, counted across replicas.** | A per-process counter lets a client send N times the limit through N replicas, the same bug as the ledger. One Redis counter per key per minute. `429` with `Retry-After`. |
| **Cache is opt-in and keyed by client.** | Most prompts should not be served from cache, so callers ask for it with `"cache": true`. The client is part of the key, so one tenant can never be served another's answer. A hit costs nothing and is logged. |
| **Jobs for long work, with separate workers.** | Bulk or slow requests should not hold an HTTP connection. Workers scale apart from the API, use the same router, and charge the same ledger. A job is visible only to the client that submitted it. SIGTERM finishes the current job before exiting. |
| **Router has no HTTP in it.** | `Router` is tested with scripted fake providers: fallback order, cost arithmetic, budget stop, alert-once, breaker open/half-open/close. The FastAPI layer is tested separately with `TestClient`. |
| **Non-root, read-only policy mount, probes, resource limits.** | The deployment is the shape a platform team expects to see, not a tutorial `kubectl run`. |

## Tests

26 tests. 20 run anywhere with no network in under a second; 6 integration tests run
against real Postgres and Redis when `GATEWAY_TEST_DATABASE_URL` and `GATEWAY_TEST_REDIS_URL`
are set, which CI does. They treat two app instances as two replicas: one shared budget, one
shared rate limit, a cache hit on the other replica, and a job submitted on one replica, run
by a separate worker connection and read on the other.

Original 14: Router: primary wins and is priced correctly; retriable
failure falls back; non-retriable failure stops; budget hard stop; alert fires once; circuit
opens after threshold and recovers after cooldown; unconfigured provider skipped; unknown
price is loud. App: auth, round trip with usage, 402 on budget, 503 with attempts when all
providers are down, health and metrics, validation. Shared state: 429 with `Retry-After`,
cache hit is free and never crosses clients, cache is off by default, jobs run and are
owner-only, an over-budget job fails cleanly, health reports the backends, and the
per-replica SQLite overspend.

## Layout

```
src/llm_gateway/
  app.py        FastAPI: /v1/chat, /v1/usage, /health, /metrics
  router.py     tier routing, fallback, budget, alerts
  circuit.py    circuit breaker
  ledger.py     SQLite request log and daily spend (single process)
  ledger_pg.py  the same ledger on Postgres, shared by every replica
  state.py      rate limiter, response cache, job queue: in-memory and Redis versions
  backends.py   picks Postgres/Redis or the local fallbacks from settings
  worker.py     llm-gateway-worker: runs queued jobs through the router
  providers.py  Anthropic and OpenAI adapters behind one Protocol
  config.py     Policy (yaml) and Settings (env)
gateway.yaml    tiers, prices, limits
Dockerfile      two-stage, non-root, healthcheck
k8s/            namespace, configmap, Postgres + Redis, API (2 replicas) + worker, kustomization
kind.yaml, Makefile, docker-compose.yml
```

## What I would add for production

- Streaming responses (SSE) and an OpenAI-compatible `/v1/chat/completions` shape so existing
  SDKs work unchanged.
- Reserve budget before the call. The check is still "read spend, then call", so two
  requests landing at the same moment can both pass and overshoot by one call each. A
  per-key reservation row (or `SELECT ... FOR UPDATE`) closes that.
- Circuit breaker state in Redis, so replicas share what they learn about a failing provider.
- Managed Postgres and Redis, a connection pool, and schema migrations (Alembic).
- Retries with backoff and a dead-letter list for jobs that fail on a retriable error.
- Prompt/response logging to object storage with PII redaction, keyed by request id.
- Semantic cache in front of the "fast" tier.
- A `HorizontalPodAutoscaler` on request latency and a `PodDisruptionBudget`.

Prices in `gateway.yaml` are illustrative. Check each provider's current list price.
