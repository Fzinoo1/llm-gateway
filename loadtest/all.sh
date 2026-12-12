#!/usr/bin/env bash
# Run every scenario against a fresh database and write one JSON file per scenario.
#   createdb gateway_load
#   GATEWAY_DATABASE_URL=postgresql://localhost/gateway_load GATEWAY_REDIS_URL=redis://localhost:6379/0 \
#     loadtest/all.sh [output dir]
set -euo pipefail
out="${1:-loadtest/results/latest}"; mkdir -p "$out"
loadtest/stack.sh up > /dev/null
python loadtest/run.py budget   --key secret-tight --burst 50   > "$out/budget.json"
python loadtest/run.py steady   --concurrency 32 --duration 20  > "$out/steady.json"
python loadtest/run.py steady   --concurrency 64 --duration 20  > "$out/steady_c64.json"
python loadtest/run.py failover --concurrency 32 --duration 30  > "$out/failover.json"
loadtest/stack.sh down; sleep 1
# the same steady run again, as if 200,000 requests had already been logged today
python - <<'PY'
import os, psycopg
with psycopg.connect(os.environ["GATEWAY_DATABASE_URL"], autocommit=True) as c:
    c.execute(
        "INSERT INTO requests (day, client, tier, provider, model, input_tokens, output_tokens,"
        " cost_usd, latency_ms, status) SELECT current_date, 'load', 'fast', 'anthropic',"
        " 'claude-haiku-5-5', 6, 500, 0.002506, 50, 'ok' FROM generate_series(1, 200000)"
    )
    c.execute("ANALYZE requests")
PY
loadtest/stack.sh up > /dev/null
python loadtest/run.py steady --concurrency 32 --duration 20 > "$out/steady_200k.json"
loadtest/stack.sh down
echo "results in $out"
