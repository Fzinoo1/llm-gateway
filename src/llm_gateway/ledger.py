"""SQLite ledger for one process: every request is logged with its cost, daily spend per key
is a running total, and budget is held for requests that are still in flight."""

from __future__ import annotations

import sqlite3
import threading
import time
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
CREATE TABLE IF NOT EXISTS daily_spend (
    client TEXT NOT NULL,
    day TEXT NOT NULL,
    spent_usd REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (client, day)
);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    client TEXT NOT NULL,
    day TEXT NOT NULL,
    amount_usd REAL NOT NULL,
    expires_at REAL NOT NULL
);
INSERT OR IGNORE INTO daily_spend (client, day, spent_usd)
    SELECT client, day, SUM(cost_usd) FROM requests GROUP BY client, day;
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
    status: str  # ok | provider_error | budget_exceeded | no_route | cache_hit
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

    def reserve(
        self, client: str, budget_usd: float, amount_usd: float, ttl_s: float
    ) -> int | None:
        """Hold `amount_usd` of today's budget for a request that is about to start.

        Returns a reservation id, or None if what is already spent plus what is already held
        for other in-flight requests has reached the budget. The check and the hold happen
        under one lock, so two requests arriving together cannot both take the last slot.
        A hold expires after `ttl_s`, so a crashed request cannot lock budget up for good.
        """
        _, day = self._now()
        now = time.time()
        with self.lock:
            spent = self.conn.execute(
                "SELECT COALESCE(SUM(spent_usd), 0) FROM daily_spend WHERE client=? AND day=?",
                (client, day),
            ).fetchone()[0]
            held = self.conn.execute(
                "SELECT COALESCE(SUM(amount_usd), 0) FROM reservations "
                "WHERE client=? AND day=? AND expires_at > ?",
                (client, day, now),
            ).fetchone()[0]
            if spent + held >= budget_usd:
                return None
            cur = self.conn.execute(
                "INSERT INTO reservations (client, day, amount_usd, expires_at) VALUES (?,?,?,?)",
                (client, day, amount_usd, now + ttl_s),
            )
            self.conn.commit()
            return cur.lastrowid

    def release(self, reservation: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM reservations WHERE id=?", (reservation,))
            self.conn.commit()

    def log(self, e: LogEntry, reservation: int | None = None) -> None:
        """Record a request, add its cost to the day's total and drop its budget hold, as one
        commit, so the hold never disappears before the spend it stood for is counted."""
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
            if e.cost_usd:
                self.conn.execute(
                    "INSERT INTO daily_spend (client, day, spent_usd) VALUES (?,?,?) "
                    "ON CONFLICT (client, day) DO UPDATE "
                    "SET spent_usd = spent_usd + excluded.spent_usd",
                    (e.client, day, e.cost_usd),
                )
            if reservation is not None:
                self.conn.execute("DELETE FROM reservations WHERE id=?", (reservation,))
            self.conn.commit()

    def spend_today(self, client: str) -> float:
        """One row lookup, however many requests the client has made today."""
        _, day = self._now()
        with self.lock:
            row = self.conn.execute(
                "SELECT COALESCE(SUM(spent_usd), 0) FROM daily_spend WHERE client=? AND day=?",
                (client, day),
            ).fetchone()
        return float(row[0])

    def summary_today(self, client: str) -> dict:
        _, day = self._now()
        with self.lock:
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
