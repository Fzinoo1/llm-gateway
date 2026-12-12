# LLM gateway

A small model gateway that sits between your applications and the LLM providers. Apps ask
for a **tier** ("fast" or "smart"), not a vendor; the gateway picks the provider, falls back
when one is down, prices every call from a config file, enforces a daily budget per client
key across every replica (Postgres), rate-limits and caches through Redis, runs long requests
on a job queue with separate workers, and exposes usage and Prometheus metrics. Ships as a
non-root container with Kubernetes manifests, and CI deploys the whole stack to a real kind
cluster on every push.

Load-tested with two replicas: about 940 requests a second at 91 ms p95 on a two-core
machine, 3.5 ms of gateway overhead at the median, and no failed requests when the primary
provider is taken down mid-run. The load test also found three bugs, which are fixed and
written up [below](#load-test).

![CI](https://github.com/fzinoo1/llm-gateway/actions/workflows/ci.yml/badge.svg)

```
app ──X-API-Key──▶ /v1/chat {tier: smart}
                      │
                      ├─ rate limit (Redis, per key per minute, all replicas) ──▶ 429
                      ├─ cache (Redis, opt-in, per client)  ──▶ free repeat answer
                      ├─ budget hold (Postgres row lock, shared)  ──▶ 402 if exhausted
                      ├─ tier "smart": [anthropic/claude-sonnet-5-5, openai/gpt-4o]
                      │     circuit breaker per provider · timeout · fallback on retriable error
                      ├─ price = tokens × config rate  ──▶ ledger + Prometheus, hold dropped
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

## Load test

`loadtest/` starts two replicas with mock providers (a fixed 50 ms for the primary, 80 ms
for the fallback, no API keys, no spend) sharing one Postgres and one Redis, and sends
requests round-robin across them as a load balancer would.

```bash
createdb gateway_load
GATEWAY_DATABASE_URL=postgresql://localhost/gateway_load GATEWAY_REDIS_URL=redis://localhost:6379/0 \
  make loadtest          # writes loadtest/results/latest/*.json
```

Measured on 12 December 2026 on a 2 vCPU, 8 GB Linux box with both replicas, Postgres 16,
Redis 7 and the load generator all sharing those two cores. That makes the absolute
throughput a floor rather than a ceiling; the before and after columns ran on the same
machine minutes apart, and that comparison is the point. Raw output is in
[`loadtest/results/2026-12-12.json`](loadtest/results/2026-12-12.json).

| Scenario | Before | After |
|---|---|---|
| **Burst:** 50 simultaneous requests on a key whose daily budget covers 4 calls | 50 let through, 12.5 times the budget spent | 4 let through, 46 refused with `402`, 1.0 times the budget |
| **Steady, 32 clients** | 561 req/s, p50 55 ms, p95 67 ms | 586 req/s, p50 53.5 ms, p95 60.5 ms |
| **Steady, 64 clients** | 511 req/s, p50 125 ms, p95 189 ms | 939 req/s, p50 65 ms, p95 91 ms |
| **Steady, 32 clients, with 200,000 requests already logged that day** | 51 req/s, p50 631 ms, p95 1,048 ms | 569 req/s, p50 55 ms, p95 66 ms |
| **Outage:** primary provider down for 10 s of a 30 s run | 0 of 8,346 requests failed | 0 of 15,046 failed; first request on the fallback 8 ms after the outage began; back on the primary once the breaker cooldown passed |

A second run on a MacBook (Postgres 16 and Redis from Homebrew) is in
[`loadtest/results/2026-12-12-macbook/`](loadtest/results/2026-12-12-macbook/).

With a 50 ms provider, a 53.5 ms median means the gateway itself (auth, rate limit, budget
hold, pricing, two Postgres transactions, metrics) adds about 3.5 ms.

### What the load test found

**1. A burst could spend the whole budget many times over.** The budget check was "read
today's spend, then call the provider". Fifty requests arriving together all read the same
figure, all passed, and a key with a $0.01 budget spent $0.125. Now a request has to hold
budget before any provider is called: `reserve()` takes a row lock on the client's daily
total (`SELECT ... FOR UPDATE`), adds up what is spent and what other in-flight requests are
holding, and either records a hold or refuses. The hold is dropped in the same transaction
that logs the call and adds its real cost. Holds expire, so a replica that dies mid-request
cannot lock budget up for good. `tests/test_concurrency.py` and `tests/test_integration.py`
check that twenty simultaneous requests across two replicas get exactly as many calls
through as the same requests would one at a time.

**2. Every request was slower than the last.** Spend was `SUM(cost)` over the day's request
log, so the cost of each request grew with the number before it. The first run looked
healthy at 560 req/s; with 200,000 rows in the day's log the same test managed 51 req/s
with a 631 ms median. Spend is now a running total in `daily_spend`, one row per client per
day, updated in the same transaction as the log insert. Reading it is a primary-key lookup
and the 200,000-row run is back to 569 req/s.

**3. Two replicas starting together on an empty database could crash one of them.**
`CREATE TABLE IF NOT EXISTS` is not safe to run concurrently in Postgres: both sessions see
"does not exist" and the loser fails with a duplicate-key error on the system catalogue.
Kubernetes would have restarted the pod and hidden it. Schema creation now happens under an
advisory lock (`pg_advisory_xact_lock`), with a test that boots six ledgers at once.

Two smaller changes came out of the same work. The Postgres ledger used one connection
behind a mutex, so every request on a replica queued for the database; it now uses a
connection pool. Together with the running total, that takes the 64-client run from 511 to
939 req/s. And the circuit breaker's
half-open state let every request through once the cooldown ended, not one: under load that
sends a whole burst to a provider that is probably still down. It now admits exactly one
probe and keeps the rest on the fallback until the probe reports back.

CI runs the burst and outage scenarios over HTTP against two replicas on every push and
fails if more than four calls get through or any request fails during the outage.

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
service containers, runs the burst and outage load scenarios against two replicas, builds
the image, smoke-tests it alone (health 200, chat a clean 503 with
no provider keys), brings up the full Compose stack and sends a job through the worker, then
loads the image into a kind cluster, deploys Postgres, Redis, two API replicas and a worker,
and sends a job through the Service to the worker.

## Design decisions

| Decision | Why |
|---|---|
| **Apps request a tier, not a model.** | Model names change monthly. Tiers do not. Re-routing "smart" to a new model is a config change with no app deploy. |
| **Prices live in `gateway.yaml`.** | Finance can update rates without a release. An unknown model raises loudly rather than pricing at zero. |
| **Fallback only on retriable errors.** | A 429, timeout or 5xx tries the next provider. A 400 is the caller's fault and is not retried elsewhere, which would double the bill for the same bad request. |
| **Circuit breaker per provider.** | After N consecutive failures the provider is skipped for a cooldown, then exactly one probe request is allowed through while the rest stay on the fallback. Stops a dead provider adding its full timeout to every request. |
| **Budget is held before the call, settled after.** | A request reserves its estimated cost under a row lock before any provider is called, so simultaneous requests on any replica are counted against each other. A request that would start past the budget gets a 402 and never reaches a provider. At 80% an alert fires once per key per day. |
| **Spend is a running total, not a query over the log.** | The request log is for audit and the usage report. The budget decision on the hot path reads one row. |
| **Postgres for money, Redis for everything that can expire.** | Spend must be exact and durable, so it is a table. Rate-limit counters, cached answers and job bodies are fine to lose and need TTLs, so they are Redis keys. Both sit behind small interfaces with local fallbacks. |
| **Rate limits per key, counted across replicas.** | A per-process counter lets a client send N times the limit through N replicas, the same bug as the ledger. One Redis counter per key per minute. `429` with `Retry-After`. |
| **Cache is opt-in and keyed by client.** | Most prompts should not be served from cache, so callers ask for it with `"cache": true`. The client is part of the key, so one tenant can never be served another's answer. A hit costs nothing and is logged. |
| **Jobs for long work, with separate workers.** | Bulk or slow requests should not hold an HTTP connection. Workers scale apart from the API, use the same router, and charge the same ledger. A job is visible only to the client that submitted it. SIGTERM finishes the current job before exiting. |
| **Router has no HTTP in it.** | `Router` is tested with scripted fake providers: fallback order, cost arithmetic, budget stop, alert-once, breaker open/half-open/close. The FastAPI layer is tested separately with `TestClient`. |
| **Non-root, read-only policy mount, probes, resource limits.** | The deployment is the shape a platform team expects to see, not a tutorial `kubectl run`. |

## Tests

36 tests. 28 run anywhere with no network in about a second; 8 integration tests run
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
per-replica SQLite overspend. Concurrency: a burst gets no more calls through than a queue
would, on one process and across two replicas on Postgres; a budget hold is released when
every provider fails or an adapter raises; an expired hold does not block; half-open admits
exactly one probe out of sixteen simultaneous callers; replicas booting together on an empty
database do not crash.

## Layout

```
src/llm_gateway/
  app.py        FastAPI: /v1/chat, /v1/usage, /health, /metrics
  router.py     tier routing, fallback, budget, alerts
  circuit.py    circuit breaker, thread-safe, single probe in half-open
  ledger.py     SQLite request log, daily spend and budget holds (single process)
  ledger_pg.py  the same ledger on Postgres with a connection pool, shared by every replica
  state.py      rate limiter, response cache, job queue: in-memory and Redis versions
  backends.py   picks Postgres/Redis or the local fallbacks from settings
  worker.py     llm-gateway-worker: runs queued jobs through the router
  providers.py  Anthropic and OpenAI adapters behind one Protocol
  mock.py       mock providers with a fixed latency and an outage switch, for load tests
  config.py     Policy (yaml) and Settings (env)
loadtest/       run.py (steady, failover, budget), stack.sh (two replicas), all.sh, results/
gateway.yaml    tiers, prices, limits
Dockerfile      two-stage, non-root, healthcheck
k8s/            namespace, configmap, Postgres + Redis, API (2 replicas) + worker, kustomization
kind.yaml, Makefile, docker-compose.yml
```

## What I would add for production

- Streaming responses (SSE) and an OpenAI-compatible `/v1/chat/completions` shape so existing
  SDKs work unchanged.
- Circuit breaker state in Redis, so replicas share what they learn about a failing provider.
  Today each replica has to see the failures itself before it opens.
- A load test on separate machines, with the generator off the box, to find the real ceiling.
- Async request handlers. Handlers are synchronous and run on a thread pool, which caps a
  replica at 40 requests in flight; fine for this, wrong for long streaming responses.
- Managed Postgres and Redis, and schema migrations (Alembic) instead of create-if-missing.
- Retries with backoff and a dead-letter list for jobs that fail on a retriable error.
- Prompt/response logging to object storage with PII redaction, keyed by request id.
- Semantic cache in front of the "fast" tier.
- A `HorizontalPodAutoscaler` on request latency and a `PodDisruptionBudget`.

Prices in `gateway.yaml` are illustrative. Check each provider's current list price.
