# LLM gateway

A small model gateway that sits between your applications and the LLM providers. Apps ask
for a **tier** ("fast" or "smart"), not a vendor; the gateway picks the provider, falls back
when one is down, prices every call from a config file, enforces a daily budget per client
key, and exposes usage and Prometheus metrics. Ships as a non-root container with Kubernetes
manifests, and CI deploys it to a real kind cluster on every push.

![CI](https://github.com/fzinoo1/llm-gateway/actions/workflows/ci.yml/badge.svg)

```
app ──X-API-Key──▶ /v1/chat {tier: smart}
                      │
                      ├─ budget check (SQLite ledger, per key, per day)  ──▶ 402 if exhausted
                      ├─ tier "smart": [anthropic/claude-sonnet-4-5, openai/gpt-4o]
                      │     circuit breaker per provider · timeout · fallback on retriable error
                      ├─ price = tokens × config rate  ──▶ ledger + Prometheus
                      └─ 80% budget ──▶ alert (log + optional Slack webhook)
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
#   "text": "...", "provider": "anthropic", "model": "claude-haiku-4-5", "tier": "fast",
#   "usage": {"input_tokens": 17, "output_tokens": 31, "cost_usd": 0.000172},
#   "latency_ms": 640, "fallback_used": false, "attempts": []
# }

curl -s localhost:8080/v1/usage -H 'X-API-Key: change-me-1' | jq   # spend today, budget, per model
curl -s localhost:8080/metrics | grep gateway_                        # Prometheus
```

### On Kubernetes (local, kind)

```bash
make image kind-up
kubectl apply -f k8s/namespace.yaml
kubectl -n llm-gateway create secret generic gateway-secrets \
  --from-literal=ANTHROPIC_API_KEY=sk-ant-... --from-literal=GATEWAY_CLIENT_KEYS='team-a:change-me:5.00'
make kind-deploy          # applies k8s/, waits for rollout, port-forwards 8080
```

The CI workflow does exactly this on every push: builds the image, smoke-tests the container
with no provider keys (health must be 200, chat must be a clean 503), loads it into a kind
cluster, applies the manifests, waits for the rollout and probes the Service.

## Design decisions

| Decision | Why |
|---|---|
| **Apps request a tier, not a model.** | Model names change monthly. Tiers do not. Re-routing "smart" to a new model is a config change with no app deploy. |
| **Prices live in `gateway.yaml`.** | Finance can update rates without a release. An unknown model raises loudly rather than pricing at zero. |
| **Fallback only on retriable errors.** | A 429, timeout or 5xx tries the next provider. A 400 is the caller's fault and is not retried elsewhere, which would double the bill for the same bad request. |
| **Circuit breaker per provider.** | After N consecutive failures the provider is skipped for a cooldown, then one probe request is allowed through. Stops a dead provider adding its full timeout to every request. |
| **Hard budget check before the call, alert after.** | A request that would start past the budget never reaches a provider (402). At 80% an alert fires once per key per day. |
| **SQLite ledger in the pod, Prometheus for fleet view.** | Each replica logs locally and exports counters; Prometheus sums across replicas. For a shared ledger across replicas, point `GATEWAY_DB_PATH` at a volume or swap the `Ledger` class for Postgres. |
| **Router has no HTTP in it.** | `Router` is tested with scripted fake providers: fallback order, cost arithmetic, budget stop, alert-once, breaker open/half-open/close. The FastAPI layer is tested separately with `TestClient`. |
| **Non-root, read-only policy mount, probes, resource limits.** | The deployment is the shape a platform team expects to see, not a tutorial `kubectl run`. |

## Tests

14 tests, no network, under a second. Router: primary wins and is priced correctly; retriable
failure falls back; non-retriable failure stops; budget hard stop; alert fires once; circuit
opens after threshold and recovers after cooldown; unconfigured provider skipped; unknown
price is loud. App: auth, round trip with usage, 402 on budget, 503 with attempts when all
providers are down, health and metrics, validation.

## Layout

```
src/llm_gateway/
  app.py        FastAPI: /v1/chat, /v1/usage, /health, /metrics
  router.py     tier routing, fallback, budget, alerts
  circuit.py    circuit breaker
  ledger.py     SQLite request log and daily spend
  providers.py  Anthropic and OpenAI adapters behind one Protocol
  config.py     Policy (yaml) and Settings (env)
gateway.yaml    tiers, prices, limits
Dockerfile      two-stage, non-root, healthcheck
k8s/            namespace, configmap, deployment + service, kustomization
kind.yaml, Makefile, docker-compose.yml
```

## What I would add for production

- Streaming responses (SSE) and an OpenAI-compatible `/v1/chat/completions` shape so existing
  SDKs work unchanged.
- Postgres ledger and Redis-backed breaker state shared across replicas.
- Per-key rate limits and request-size limits in addition to spend.
- Prompt/response logging to object storage with PII redaction, keyed by request id.
- Semantic cache in front of the "fast" tier.
- A `HorizontalPodAutoscaler` on request latency and a `PodDisruptionBudget`.

Prices in `gateway.yaml` are illustrative. Check each provider's current list price.
