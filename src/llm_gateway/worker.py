"""Background worker: takes queued chat jobs and runs them through the same router as the API.

Long or bulk requests (summarising a batch of documents overnight, say) should not hold an
HTTP connection open. The client posts to /v1/jobs, gets an id straight back, and polls
/v1/jobs/{id}. Workers scale separately from the API, and every job is priced and charged
to the client's budget exactly as a live request is.

Run:  llm-gateway-worker      (needs GATEWAY_REDIS_URL so the API and the worker share a queue)
"""

from __future__ import annotations

import logging
import signal
import time

from dotenv import load_dotenv

from llm_gateway.config import ClientKey, Policy, Settings
from llm_gateway.providers import Message, build_providers
from llm_gateway.router import BudgetExceeded, NoRouteAvailable, Router
from llm_gateway.state import JobQueue

log = logging.getLogger("gateway.worker")


def process(job: dict, router: Router, keys_by_name: dict[str, ClientKey], queue: JobQueue) -> str:
    """Run one job and record the outcome on it. Returns the final status."""
    key = keys_by_name.get(job["client"])
    if key is None:
        queue.update(job["id"], status="failed", error="client key no longer exists")
        return "failed"
    req = job["request"]
    messages = [Message(m["role"], m["content"]) for m in req["messages"]]
    try:
        r = router.route(key, req.get("tier", "fast"), messages, req.get("max_tokens", 512))
    except BudgetExceeded as e:
        queue.update(job["id"], status="failed", error=f"budget_exceeded: {e}")
        return "failed"
    except NoRouteAvailable as e:
        queue.update(job["id"], status="failed", error="no provider available", attempts=e.attempts)
        return "failed"
    c = r.completion
    queue.update(
        job["id"],
        status="done",
        finished=time.time(),
        result={
            "text": c.text,
            "provider": r.provider,
            "model": c.model,
            "usage": {
                "input_tokens": c.input_tokens,
                "output_tokens": c.output_tokens,
                "cost_usd": r.cost_usd,
            },
            "fallback_used": r.fallback_used,
            "attempts": r.attempts,
        },
    )
    return "done"


def main() -> None:
    from llm_gateway.backends import make_ledger, make_state

    load_dotenv()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings()
    if not settings.redis_url:
        raise SystemExit("GATEWAY_REDIS_URL is required: the worker and the API must share a queue")
    router = Router(Policy.load(settings.policy_path), build_providers(), make_ledger(settings))
    queue = make_state(settings).jobs
    keys = {k.name: k for k in settings.parsed_keys().values()}

    running = True

    def stop(*_):
        nonlocal running
        running = False
        log.info("stopping after the current job")

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log.info("worker started (ledger=%s, queue=%s)", router.ledger.backend, queue.backend)
    while running:
        job = queue.pop(timeout_s=2)
        if job:
            status = process(job, router, keys, queue)
            log.info("job %s for %s: %s", job["id"], job["client"], status)


if __name__ == "__main__":
    main()
