"""Load test for the gateway. Starts nothing itself: point it at running replicas.

    python loadtest/run.py steady   --urls http://127.0.0.1:8081,http://127.0.0.1:8082
    python loadtest/run.py failover --urls ... --fail-dir /tmp/gw-fail
    python loadtest/run.py budget   --urls ... --key secret-tight

Requests go round-robin across the URLs, the way a load balancer would spread them over
replicas. Closed loop: each of N virtual clients sends its next request as soon as the last
one returns. Prints one JSON object.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections import Counter
from pathlib import Path

import aiohttp

BODY = {"tier": "fast", "messages": [{"role": "user", "content": "One line on circuit breakers."}]}


def pct(xs: list[float], p: float) -> float:
    if not xs:
        return 0.0
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(p / 100 * (len(xs) - 1))))]


def summarise(samples: list[tuple[float, float, int, str, bool]], seconds: float) -> dict:
    lat = [s[1] * 1000 for s in samples if s[2] == 200]
    return {
        "requests": len(samples),
        "seconds": round(seconds, 2),
        "requests_per_second": round(len(samples) / seconds, 1) if seconds else 0,
        "status": dict(sorted(Counter(str(s[2]) for s in samples).items())),
        "served_by": dict(sorted(Counter(s[3] for s in samples if s[2] == 200).items())),
        "fallback_used": sum(1 for s in samples if s[4]),
        "latency_ms": {
            "p50": round(pct(lat, 50), 1),
            "p95": round(pct(lat, 95), 1),
            "p99": round(pct(lat, 99), 1),
            "max": round(max(lat), 1) if lat else 0,
            "mean": round(statistics.fmean(lat), 1) if lat else 0,
        },
    }


async def post(session, url: str, key: str) -> tuple[int, dict]:
    async with session.post(f"{url}/v1/chat", json=BODY, headers={"X-API-Key": key}) as r:
        return r.status, (await r.json() if r.status == 200 else {})


async def closed_loop(urls, key, concurrency, duration, on_tick=None):
    """Returns samples of (start offset s, latency s, status, provider, fallback_used)."""
    samples: list[tuple[float, float, int, str, bool]] = []
    conn = aiohttp.TCPConnector(limit=0)
    async with aiohttp.ClientSession(connector=conn) as session:
        t0 = time.perf_counter()
        stop = t0 + duration

        async def worker(i: int) -> None:
            n = i
            while time.perf_counter() < stop:
                url = urls[n % len(urls)]
                n += 1
                s = time.perf_counter()
                status, body = await post(session, url, key)
                e = time.perf_counter()
                samples.append(
                    (
                        s - t0,
                        e - s,
                        status,
                        body.get("provider", "-"),
                        bool(body.get("fallback_used")),
                    )
                )

        tasks = [asyncio.create_task(worker(i)) for i in range(concurrency)]
        if on_tick:
            tasks.append(asyncio.create_task(on_tick(t0)))
        await asyncio.gather(*tasks)
        return samples, time.perf_counter() - t0


async def steady(a) -> dict:
    samples, secs = await closed_loop(a.urls, a.key, a.concurrency, a.duration)
    out = summarise(samples, secs)
    out["concurrency"] = a.concurrency
    out["gateway_overhead_ms_p50"] = round(out["latency_ms"]["p50"] - a.provider_latency_ms, 1)
    out["gateway_overhead_ms_p95"] = round(out["latency_ms"]["p95"] - a.provider_latency_ms, 1)
    return out


async def failover(a) -> dict:
    """Take the primary provider down a third of the way in and bring it back at two thirds."""
    flag = Path(a.fail_dir) / "anthropic"
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.unlink(missing_ok=True)
    down_at, up_at = a.duration / 3, 2 * a.duration / 3

    async def outage(t0: float) -> None:
        await asyncio.sleep(down_at)
        flag.touch()
        await asyncio.sleep(up_at - down_at)
        flag.unlink(missing_ok=True)

    samples, secs = await closed_loop(a.urls, a.key, a.concurrency, a.duration, outage)
    before = [s for s in samples if s[0] < down_at]
    during = [s for s in samples if down_at <= s[0] < up_at]
    after = [s for s in samples if s[0] >= up_at]
    first_fb = min((s[0] for s in during if s[4]), default=None)
    return {
        "concurrency": a.concurrency,
        "outage_window_s": [round(down_at, 1), round(up_at, 1)],
        "failed_requests": sum(1 for s in samples if s[2] != 200),
        "first_fallback_after_outage_ms": (
            round((first_fb - down_at) * 1000, 1) if first_fb is not None else None
        ),
        "before": summarise(before, down_at),
        "during_outage": summarise(during, up_at - down_at),
        "after_recovery": summarise(after, secs - up_at),
    }


async def budget(a) -> dict:
    """Fire a burst at a key whose daily budget covers only a few calls and count how many
    are let through. Each mock call costs a fixed amount, so the fair number is known."""
    async with aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=0)) as session:
        results = await asyncio.gather(
            *(post(session, a.urls[i % len(a.urls)], a.key) for i in range(a.burst))
        )
        codes = [status for status, _ in results]
        async with session.get(f"{a.urls[0]}/v1/usage", headers={"X-API-Key": a.key}) as r:
            usage = await r.json()
    return {
        "burst": a.burst,
        "status": dict(sorted(Counter(str(c) for c in codes).items())),
        "calls_let_through": sum(1 for c in codes if c == 200),
        "daily_budget_usd": usage["daily_budget_usd"],
        "spent_usd": usage["spent_today_usd"],
        "overspend_x": round(usage["spent_today_usd"] / usage["daily_budget_usd"], 2),
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("scenario", choices=["steady", "failover", "budget"])
    p.add_argument("--urls", default="http://127.0.0.1:8081,http://127.0.0.1:8082")
    p.add_argument("--key", default="secret-load")
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--duration", type=float, default=20)
    p.add_argument("--provider-latency-ms", type=float, default=50)
    p.add_argument("--fail-dir", default="/tmp/gw-fail")
    p.add_argument("--burst", type=int, default=50)
    a = p.parse_args()
    a.urls = a.urls.split(",")
    fn = {"steady": steady, "failover": failover, "budget": budget}[a.scenario]
    print(json.dumps({"scenario": a.scenario, **asyncio.run(fn(a))}, indent=2))


if __name__ == "__main__":
    main()
