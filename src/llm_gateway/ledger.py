"""SQLite ledger: every request is logged with its cost; daily spend per key is a query."""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    day TEXT NOT NULL,
    client TEXT NOT NULL,
    tier TEXT NOT NULL,
    provider TEXT,
    model TEXT,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    latency_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    fallback_used INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_requests_client_day ON requests(client, day);
"""


@dataclass
class LogEntry:
    client: str
    tier: str
    provider: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    latency_ms: int
    status: str  # ok | provider_error | budget_exceeded | no_route
    fallback_used: bool
    error: str | None = None


class Ledger:
    backend = "sqlite"

    def __init__(self, path: str = ":memory:"):
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.executescript(SCHEMA)
        self.lock = threading.Lock()

    @staticmethod
    def _now() -> tuple[str, str]:
        now = datetime.now(UTC)
        return now.isoformat(timespec="seconds"), now.date().isoformat()

    def log(self, e: LogEntry) -> None:
        ts, day = self._now()
        with self.lock:
            self.conn.execute(
                "INSERT INTO requests (ts, day, client, tier, provider, model, input_tokens, "
                "output_tokens, cost_usd, latency_ms, status, fallback_used, error) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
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
                    int(e.fallback_used),
                    e.error,
                ),
            )
            self.conn.commit()

    def spend_today(self, client: str) -> float:
        _, day = self._now()
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM requests WHERE client=? AND day=?",
            (client, day),
        ).fetchone()
        return float(row[0])

    def summary_today(self, client: str) -> dict:
        _, day = self._now()
        rows = self.conn.execute(
            "SELECT provider, model, COUNT(*), SUM(input_tokens), SUM(output_tokens), "
            "SUM(cost_usd), AVG(latency_ms), SUM(fallback_used) FROM requests "
            "WHERE client=? AND day=? AND status='ok' GROUP BY provider, model",
            (client, day),
        ).fetchall()
        return {
            "day": day,
            "by_model": [
                {
                    "provider": r[0],
                    "model": r[1],
                    "requests": r[2],
                    "input_tokens": r[3],
                    "output_tokens": r[4],
                    "cost_usd": round(r[5], 6),
                    "avg_latency_ms": int(r[6] or 0),
                    "fallbacks": r[7],
                }
                for r in rows
            ],
        }
