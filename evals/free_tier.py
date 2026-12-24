"""Keeps a scoring run inside Gemini's free limits.

Without this, hitting a limit would look like a model failure, the agent would fall back to its
rules, and the score would partly measure the rules.
"""

import os
import re
import threading
import time
from collections.abc import Callable

import httpx2

SECONDS_APART = 5.0  # At most 12 requests a minute.
TRIES = 6


class QuotaUsedUp(Exception):
    """The free requests are gone for now. Not a PolicyFailed, so the agent cannot absorb it."""


class Patient(httpx2.BaseTransport):
    """Spaces requests out, and waits when the API says it is busy or the minute is used up."""

    def __init__(
        self,
        inner: httpx2.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        # A custom transport does not pick up the proxy setting by itself.
        self._inner = inner or httpx2.HTTPTransport(proxy=os.environ.get("HTTPS_PROXY"))
        self._sleep, self._lock, self._next = sleep, threading.Lock(), 0.0

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        with self._lock:
            for attempt in range(TRIES):
                self._sleep(max(0.0, self._next - time.monotonic()))
                self._next = time.monotonic() + SECONDS_APART
                response = self._inner.handle_request(request)
                if response.status_code not in (429, 500, 502, 503, 504):
                    return response
                text = response.read().decode("utf-8", "replace")
                if response.status_code == 429 and "PerDay" in text:
                    raise QuotaUsedUp("today's free requests are used up")
                asked = re.search(r'"retryDelay":\s*"(\d+)', text)
                self._sleep(float(asked[1]) + 1 if asked else 5.0 * 2**attempt)
        raise QuotaUsedUp(f"the API still answered {response.status_code} after {TRIES} tries")
