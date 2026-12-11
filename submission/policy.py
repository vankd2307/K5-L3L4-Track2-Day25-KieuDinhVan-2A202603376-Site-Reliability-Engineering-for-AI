"""Gateway reliability policy — THIS is the file you edit (Parts B and C).

The frozen gateway (vlab/gateway.py) imports this module and calls the hooks
below on every request. The starter version runs, but it is naive on purpose:
no retry, no circuit breaker, no per-tenant limit, no load shedding. Measure
it first (`make baseline`, `make chaos`), then improve one hook at a time and
measure again. Keep every change you can justify with a number.

Rules: standard library only; do not import from vlab/; keep hook signatures.
"""
from __future__ import annotations

import random
import threading
import time

# --------------------------------------------------------------------------
# Tunables. The lab reads these; justify each value in REPORT.md.
# --------------------------------------------------------------------------
CONFIG = {
    "primary_model": "main-large",
    "fallback_model": "fallback-small",  # degrade instead of failing when primary is down
    "max_attempts": 2,               # total tries per model; 1-0.2^4 = 0.9984 at 20% 503, amp ~1.25
    "request_timeout_s": 10.0,       # per provider call
    "max_inflight": 12,              # 6 slots + queue of ~9 (628 ms / ~66 ms per freed slot) = 15, minus margin
    "tenant_rate_per_s": 12.0,       # shop at 8 req/s (chaos) passes with ~0% rejected; noisy capped
    "tenant_burst": 12,              # absorbs Poisson clumps of legitimate tenants
    "breaker_failure_threshold": 5,  # consecutive failures that open the breaker (B)
    "breaker_reset_s": 2.0,          # how long the breaker stays open (B)
    # --- added knobs (read only by this file; chosen by measurement, see REPORT) ---
    "backoff_base_s": 0.3,           # first retry waits U(0, 0.3 s)
    "backoff_cap_s": 0.3,            # 800 - 172 (failed call) - 172 (retry TTFT) = 456 ms, minus margin
    "honour_retry_after": False,     # B3: retry-after >= 1 s would blow the 800 ms TTFT SLO
    "shed_p95_ttft_ms": None,        # off: max_inflight alone keeps ramp p95 under the SLO
}

_RETRYABLE = frozenset({429, 500, 502, 503, 504})


# --------------------------------------------------------------------------
# B1 · Retry with backoff
# --------------------------------------------------------------------------
def backoff_delay(attempt: int, retry_after_s: float | None, rng: random.Random) -> float:
    """Seconds to wait before retry number `attempt` (1 = first retry).

    `retry_after_s` is the provider's `retry-after` header when it sent a 429,
    else None. Exponential backoff with full jitter, capped so a retry never
    blows the TTFT SLO on its own; retry-after is waited out only when
    CONFIG["honour_retry_after"] is set.
    """
    cap = float(CONFIG["backoff_cap_s"])
    # Full jitter: U(0, min(cap, base * 2^(attempt-1))) spreads retries out.
    delay = rng.uniform(0.0, min(cap, float(CONFIG["backoff_base_s"]) * 2 ** (attempt - 1)))
    if retry_after_s is not None and CONFIG["honour_retry_after"]:
        # Provider said "not before X s": wait it out even past the TTFT cap.
        return max(delay, float(retry_after_s))
    return max(0.0, delay)


def is_retryable(status: int) -> bool:
    """Only transient failures: 429 (rate limited, will clear) and 5xx/504
    (overload, outage, timeout). Other 4xx (400, 401, 403, 404, 422) are
    deterministic: the same request fails again, so retrying only adds load."""
    return status in _RETRYABLE


# --------------------------------------------------------------------------
# B2 · Circuit breaker (one instance per model)
# --------------------------------------------------------------------------
class CircuitBreaker:
    """Closed -> open after N consecutive failures -> half-open after
    `reset_s` (one probe at a time) -> closed on success / open on failure.
    Thread-safe: the gateway calls it from many threads."""

    def __init__(self, failure_threshold: int, reset_s: float):
        self.failure_threshold = failure_threshold
        self.reset_s = reset_s
        self.state = "closed"
        self.failures = 0
        self.opened_at = 0.0
        self.probe_inflight = False
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.state == "closed":
                return True
            if self.state == "open":
                if now() - self.opened_at < self.reset_s:
                    return False
                self.state = "half_open"
                self.probe_inflight = False
            # half-open: exactly one probe at a time
            if self.probe_inflight:
                return False
            self.probe_inflight = True
            return True

    def record(self, success: bool) -> None:
        with self.lock:
            if success:
                self.state, self.failures, self.probe_inflight = "closed", 0, False
                return
            self.failures += 1
            if self.state == "half_open" or self.failures >= self.failure_threshold:
                self.state, self.opened_at, self.probe_inflight = "open", now(), False


# --------------------------------------------------------------------------
# C1 · Per-tenant token bucket
# --------------------------------------------------------------------------
class TokenBucket:
    """Requests-per-second limit for one tenant: refill `rate_per_s` tokens
    per second up to `burst`, take one per request; thread-safe."""

    def __init__(self, rate_per_s: float, burst: int):
        self.rate_per_s = rate_per_s
        self.burst = burst
        self.lock = threading.Lock()
        self.tokens = float(burst)
        self.last = now()

    def allow(self) -> bool:
        with self.lock:
            t = now()
            self.tokens = min(float(self.burst), self.tokens + (t - self.last) * self.rate_per_s)
            self.last = t
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                return True
            return False


# --------------------------------------------------------------------------
# C2 · Admission control / load shedding
# --------------------------------------------------------------------------
def should_shed(inflight: int, recent_p95_ttft_ms: float | None) -> bool:
    """Called before a request is admitted. Return True to answer 503 now
    (fast failure) instead of queueing a request that will miss the SLO anyway.
    `inflight` = requests currently inside the gateway; `recent_p95_ttft_ms` =
    p95 TTFT of the last ~50 completed requests (None until enough data).
    Sheds on the concurrency cap, and (if configured) on recent p95 TTFT."""
    if inflight >= int(CONFIG["max_inflight"]):
        return True
    limit = CONFIG.get("shed_p95_ttft_ms")
    return limit is not None and recent_p95_ttft_ms is not None and recent_p95_ttft_ms > float(limit)


def now() -> float:
    return time.monotonic()
