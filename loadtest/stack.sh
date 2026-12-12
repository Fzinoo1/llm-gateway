#!/usr/bin/env bash
# Start (or stop) two gateway replicas with mock providers, sharing one Postgres and one Redis.
#   loadtest/stack.sh up     needs GATEWAY_DATABASE_URL and GATEWAY_REDIS_URL
#   loadtest/stack.sh down
set -euo pipefail
PIDS=/tmp/gw-loadtest.pids
case "${1:-up}" in
  up)
    : "${GATEWAY_DATABASE_URL:?set GATEWAY_DATABASE_URL}" "${GATEWAY_REDIS_URL:?set GATEWAY_REDIS_URL}"
    export GATEWAY_MOCK_PROVIDERS="${GATEWAY_MOCK_PROVIDERS:-anthropic:50,openai:80}"
    export GATEWAY_MOCK_FAIL_DIR=/tmp/gw-fail
    export GATEWAY_POLICY_PATH="${GATEWAY_POLICY_PATH:-loadtest/gateway.loadtest.yaml}"
    # load: no budget, no rate limit.  tight: a budget worth four mock calls (about $0.0025 each).
    export GATEWAY_CLIENT_KEYS="${GATEWAY_CLIENT_KEYS:-load:secret-load:0,tight:secret-tight:0.01}"
    mkdir -p /tmp/gw-fail; rm -f /tmp/gw-fail/anthropic /tmp/gw-fail/openai; : > "$PIDS"
    for port in 8081 8082; do
      uvicorn llm_gateway.app:app --host 127.0.0.1 --port "$port" --log-level warning \
        > "/tmp/gw-$port.log" 2>&1 &
      echo $! >> "$PIDS"
    done
    for port in 8081 8082; do
      for _ in $(seq 1 40); do curl -fs "127.0.0.1:$port/health" > /dev/null && break || sleep 0.5; done
      curl -fs "127.0.0.1:$port/health"; echo
    done ;;
  down)
    [ -f "$PIDS" ] && xargs -r kill < "$PIDS" 2>/dev/null || true
    : > "$PIDS" ;;
esac
