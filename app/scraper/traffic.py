"""Per-domain rate pacing and per-source circuit breakers."""
from __future__ import annotations

import asyncio
import random
import time
import urllib.parse
from dataclasses import dataclass

ANTI_BOT_DOMAINS = {
    "www.linkedin.com": (1, 1.5, 3.0),
    "linkedin.com": (1, 1.5, 3.0),
    "in.linkedin.com": (1, 1.5, 3.0),
    "internshala.com": (2, 0.8, 1.8),
    "wellfound.com": (1, 1.2, 2.5),
}


class DomainTrafficController:
    """Per-domain concurrency cap and randomized inter-request pacing."""

    def __init__(self, default_concurrency: int = 4):
        self.default_concurrency = default_concurrency
        self._sems: dict[str, asyncio.Semaphore] = {}
        self._last_req: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _domain_for(self, url: str) -> str:
        return (urllib.parse.urlparse(url).hostname or "default").lower()

    async def acquire(self, url: str) -> tuple[asyncio.Semaphore, str]:
        domain = self._domain_for(url)
        cfg = ANTI_BOT_DOMAINS.get(domain)
        cap = cfg[0] if cfg else self.default_concurrency
        if domain not in self._sems:
            self._sems[domain] = asyncio.Semaphore(cap)
            self._locks[domain] = asyncio.Lock()

        sem = self._sems[domain]
        await sem.acquire()
        if cfg:
            _, min_d, max_d = cfg
            async with self._locks[domain]:
                elapsed = time.monotonic() - self._last_req.get(domain, 0.0)
                wait_for = random.uniform(min_d, max_d) - elapsed
                if wait_for > 0:
                    await asyncio.sleep(wait_for)
                self._last_req[domain] = time.monotonic()
        return sem, domain


@dataclass
class _BreakerState:
    failures: int = 0
    open_until: float = 0.0
    last_error: str = ""


class CircuitBreakerRegistry:
    """Per-source circuit breaker with exponential cooldown."""

    def __init__(self, failure_threshold: int = 3, base_cooldown_seconds: float = 60.0):
        self.failure_threshold = failure_threshold
        self.base_cooldown = base_cooldown_seconds
        self._states: dict[str, _BreakerState] = {}

    def is_open(self, source_name: str) -> bool:
        st = self._states.get(source_name)
        if not st:
            return False
        if st.open_until > time.monotonic():
            return True
        return False

    def record_success(self, source_name: str) -> None:
        self._states[source_name] = _BreakerState(failures=0, open_until=0.0, last_error="")

    def record_failure(self, source_name: str, error: str = "") -> None:
        st = self._states.setdefault(source_name, _BreakerState())
        st.failures += 1
        st.last_error = error
        if st.failures >= self.failure_threshold:
            exponent = min(4, st.failures - self.failure_threshold)
            st.open_until = time.monotonic() + (self.base_cooldown * (2**exponent))

    def snapshot(self) -> dict[str, dict[str, object]]:
        now = time.monotonic()
        return {
            name: {
                "failures": st.failures,
                "open": st.open_until > now,
                "cooldown_remaining_s": max(0, int(st.open_until - now)),
                "last_error": st.last_error,
            }
            for name, st in self._states.items()
        }
