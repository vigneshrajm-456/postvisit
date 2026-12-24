"""
PostVisit AI - circuit breaker per LLM provider (docs/reliability.md, section 3.5).

Without it, every consultation during a provider outage waits through that provider's
timeout first (20 s for Groq, 30 s for Cloudflare) before moving on. With it, after
FAILURE_THRESHOLD failures within WINDOW_SECONDS the provider is skipped for
OPEN_SECONDS; then one trial request is let through (half-open): success closes the
breaker, failure opens it again.
"""

import threading
import time
from typing import Callable, Dict

FAILURE_THRESHOLD = 5
WINDOW_SECONDS = 60.0
OPEN_SECONDS = 60.0


class CircuitBreaker:
    def __init__(self, failure_threshold: int = FAILURE_THRESHOLD, window_seconds: float = WINDOW_SECONDS,
                 open_seconds: float = OPEN_SECONDS, clock: Callable[[], float] = time.monotonic):
        self.failure_threshold = failure_threshold
        self.window_seconds = window_seconds
        self.open_seconds = open_seconds
        self.clock = clock
        self._failures = []
        self._opened_at = None
        self._trial_in_flight = False
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._state()

    def _state(self) -> str:
        if self._opened_at is None:
            return "closed"
        if self.clock() - self._opened_at >= self.open_seconds:
            return "half_open"
        return "open"

    def allow(self) -> bool:
        """True if a request may go to this provider now."""
        with self._lock:
            state = self._state()
            if state == "closed":
                return True
            if state == "half_open" and not self._trial_in_flight:
                self._trial_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures.clear()
            self._opened_at = None
            self._trial_in_flight = False

    def record_failure(self) -> None:
        with self._lock:
            now = self.clock()
            if self._state() == "half_open":
                self._opened_at, self._trial_in_flight = now, False
                return
            self._failures = [t for t in self._failures if now - t < self.window_seconds] + [now]
            if len(self._failures) >= self.failure_threshold:
                self._opened_at = now
                self._failures.clear()

    def snapshot(self) -> Dict[str, object]:
        with self._lock:
            state = self._state()
            remaining = None
            if state == "open":
                remaining = round(self.open_seconds - (self.clock() - self._opened_at), 1)
            return {"state": state, "recent_failures": len(self._failures), "seconds_until_trial": remaining}


_breakers: Dict[str, CircuitBreaker] = {}
_registry_lock = threading.Lock()


def breaker_for(name: str) -> CircuitBreaker:
    """One breaker per provider and model, shared by every thread in the process."""
    with _registry_lock:
        if name not in _breakers:
            _breakers[name] = CircuitBreaker()
        return _breakers[name]


def all_breakers() -> Dict[str, Dict[str, object]]:
    with _registry_lock:
        return {name: b.snapshot() for name, b in _breakers.items()}


def reset_breakers() -> None:
    with _registry_lock:
        _breakers.clear()
