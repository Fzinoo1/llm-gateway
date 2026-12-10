"""Postgres ledger: the same interface as the SQLite one, shared by every gateway replica.

With SQLite each replica keeps its own file, so each one tracks spend separately and a client
can spend up to (replicas x budget) a day. With Postgres every replica reads and writes one
table, so a budget is a budget.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime

import psycopg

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
"""


class PostgresLedger:
    backend = "postgres"

    def __init__(self, url: str, connect_timeout_s: float = 60):
        self.lock = threading.Lock()
        self.conn = self._connect(url, connect_timeout_s)
        with self.lock:
            self.conn.execute(SCHEMA)

    @staticmethod
    def _connect(url: str, timeout_s: float) -> psycopg.Connection:
        """Retry while the database starts: in Compose or Kubernetes the gateway may start first."""
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                return psycopg.connect(url, autocommit=True)
            except psycopg.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)

    @staticmethod
    def _now() -> tuple[str, str]:
        now = datetime.now(UTC)
        return now.isoformat(timespec="seconds"), now.date().isoformat()

    def log(self, e: LogEntry) -> None:
        _, day = self._now()
        with self.lock:
            self.conn.execute(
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

    def spend_today(self, client: str) -> float:
        _, day = self._now()
        with self.lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM requests WHERE client=%s AND day=%s",
                (client, day),
            ).fetchone()
        return float(row[0])

    def summary_today(self, client: str) -> dict:
        _, day = self._now()
        with self.lock:
            rows = self.conn.execute(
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
