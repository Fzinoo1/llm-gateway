"""Postgres ledger: the same interface as the SQLite one, shared by every gateway replica.

With SQLite each replica keeps its own file, so each one tracks spend separately and a client
can spend up to (replicas x budget) a day. With Postgres every replica reads and writes the
same tables, so a budget is a budget.

Three things here exist because a load test found the problem they fix:

* `daily_spend` is a running total per client per day. Summing the request log on every
  call made each request slower than the one before as the day's log grew.
* `reserve()` takes a row lock on that total before admitting a request. A plain "read the
  spend, then call the provider" let 50 simultaneous requests all read "$0 spent".
* Connections come from a pool. One shared connection behind a mutex made every request
  on a replica queue for the database one at a time.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg_pool import ConnectionPool

from llm_gateway.ledger import LogEntry

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id BIGSERIAL PRIMARY KEY,
    ts TIMESTAMPTZ NOT NULL DEFAULT now(),
    day DATE NOT NULL,
    client TEXT NOT NULL,
    tier TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd NUMERIC(14, 6) NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    fallback_used BOOLEAN NOT NULL DEFAULT FALSE,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_client_day ON requests (client, day);
CREATE TABLE IF NOT EXISTS daily_spend (
    client TEXT NOT NULL,
    day DATE NOT NULL,
    spent_usd NUMERIC(14, 6) NOT NULL DEFAULT 0,
    PRIMARY KEY (client, day)
);
CREATE TABLE IF NOT EXISTS reservations (
    id BIGSERIAL PRIMARY KEY,
    client TEXT NOT NULL,
    day DATE NOT NULL,
    amount_usd NUMERIC(14, 6) NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_reservations_client_day ON reservations (client, day);
INSERT INTO daily_spend (client, day, spent_usd)
    SELECT client, day, SUM(cost_usd) FROM requests GROUP BY client, day
    ON CONFLICT DO NOTHING;
"""

# Any constant works; every replica must use the same one.
SCHEMA_LOCK = 7_203_114


class PostgresLedger:
    backend = "postgres"

    def __init__(self, url: str, pool_size: int = 10, connect_timeout_s: float = 60):
        self._wait_for_database(url, connect_timeout_s)
        self.pool = ConnectionPool(url, min_size=1, max_size=pool_size, open=True)
        with self.pool.connection() as conn:
            # Replicas start together. Without this lock two of them can both run
            # CREATE TABLE IF NOT EXISTS on an empty database and one crashes with a
            # duplicate-key error on the system catalogue.
            conn.execute("SELECT pg_advisory_xact_lock(%s)", (SCHEMA_LOCK,))
            conn.execute(SCHEMA)

    @staticmethod
    def _wait_for_database(url: str, timeout_s: float) -> None:
        """Retry while the database starts: in Compose or Kubernetes the gateway may start first."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                psycopg.connect(url, connect_timeout=5).close()
                return
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)

    def close(self) -> None:
        self.pool.close()

    @staticmethod
    def _now() -> tuple[str, str]:
        now = datetime.now(UTC)
        return now.isoformat(timespec="seconds"), now.date().isoformat()

    def reserve(
        self, client: str, budget_usd: float, amount_usd: float, ttl_s: float
    ) -> int | None:
        """Hold `amount_usd` of today's budget for a request that is about to start.

        Returns a reservation id, or None if what is already spent plus what is already held
        for other in-flight requests has reached the budget. `SELECT ... FOR UPDATE` on the
        client's daily row makes concurrent requests, on any replica, take turns here, so
        two cannot both take the last slot. A hold expires after `ttl_s`, so a replica that
        dies mid-request cannot lock budget up for good.
        """
        _, day = self._now()
        expires = datetime.now(UTC) + timedelta(seconds=ttl_s)
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO daily_spend (client, day) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (client, day),
            )
            spent = conn.execute(
                "SELECT spent_usd FROM daily_spend WHERE client=%s AND day=%s FOR UPDATE",
                (client, day),
            ).fetchone()[0]
            held = conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM reservations "
                "WHERE client=%s AND day=%s AND expires_at > now()",
                (client, day),
            ).fetchone()[0]
            if float(spent) + float(held) >= budget_usd:
                return None
            return conn.execute(
                "INSERT INTO reservations (client, day, amount_usd, expires_at) "
                "VALUES (%s,%s,%s,%s) RETURNING id",
                (client, day, amount_usd, expires),
            ).fetchone()[0]

    def release(self, reservation: int) -> None:
        with self.pool.connection() as conn:
            conn.execute("DELETE FROM reservations WHERE id=%s", (reservation,))

    def log(self, e: LogEntry, reservation: int | None = None) -> None:
        """Record a request, add its cost to the day's total and drop its budget hold, in one
        transaction, so the hold never disappears before the spend it stood for is counted."""
        _, day = self._now()
        with self.pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO requests (day, client, tier, provider, model, input_tokens, "
                "output_tokens, cost_usd, latency_ms, status, fallback_used, error) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    day,
                    e.client,
                    e.tier,
                    e.provider,
                    e.model,
                    e.input_tokens,
                    e.output_tokens,
                    e.cost_usd,
                    e.latency_ms,
                    e.status,
                    e.fallback_used,
                    e.error,
                ),
            )
            if e.cost_usd:
                conn.execute(
                    "INSERT INTO daily_spend (client, day, spent_usd) VALUES (%s,%s,%s) "
                    "ON CONFLICT (client, day) DO UPDATE "
                    "SET spent_usd = daily_spend.spent_usd + EXCLUDED.spent_usd",
                    (e.client, day, e.cost_usd),
                )
            if reservation is not None:
                conn.execute("DELETE FROM reservations WHERE id=%s", (reservation,))

    def spend_today(self, client: str) -> float:
        """One primary-key lookup, however many requests the client has made today."""
        _, day = self._now()
        with self.pool.connection() as conn:
            row = conn.execute(
                "SELECT spent_usd FROM daily_spend WHERE client=%s AND day=%s", (client, day)
            ).fetchone()
        return float(row[0]) if row else 0.0

    def summary_today(self, client: str) -> dict:
        _, day = self._now()
        with self.pool.connection() as conn:
            rows = conn.execute(
                "SELECT provider, model, COUNT(*), SUM(input_tokens), SUM(output_tokens), "
                "SUM(cost_usd), AVG(latency_ms), SUM(fallback_used::int) FROM requests "
                "WHERE client=%s AND day=%s AND status='ok' GROUP BY provider, model "
                "ORDER BY provider, model",
                (client, day),
            ).fetchall()
        return {
            "day": day,
            "by_model": [
                {
                    "provider": r[0],
                    "model": r[1],
                    "requests": r[2],
                    "input_tokens": int(r[3]),
                    "output_tokens": int(r[4]),
                    "cost_usd": round(float(r[5]), 6),
                    "avg_latency_ms": int(r[6] or 0),
                    "fallbacks": int(r[7]),
                }
                for r in rows
            ],
        }
