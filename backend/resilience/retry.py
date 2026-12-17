"""Bounded retry with exponential backoff for transient external calls.

Calls that leave this process — the Home Assistant button endpoint, snapshot
fetches — can fail transiently (network blips, a 503 while a peer restarts).
retry_call reruns such a call up to ``attempts`` times, sleeping
``min(max_delay, base_delay * backoff**(attempt-1))`` between attempts so a
struggling peer gets room to recover without the caller stalling forever.
``retry_on`` lets a caller refuse to retry failures that retrying cannot fix
(e.g. an HTTP 401: a bad token will not fix itself).

This is deliberately NOT used for the tracking loop's snapshot: that path
has its own give-up policy (``SNAPSHOT_FAILURE_LIMIT`` consecutive failures
mark the cover offline), so wrapping it here would hide the failures that
policy counts and sleep inside the tracking loop instead of degrading.
"""

import time
from collections.abc import Callable
from typing import Any


def retry_call(
    fn: Callable[[], Any],
    *,
    attempts: int = 3,
    base_delay: float = 0.5,
    backoff: float = 2.0,
    max_delay: float = 4.0,
    retry_on: Callable[[Exception], bool] | None = None,
    on_retry: Callable[[int, Exception], object] | None = None,
) -> Any:
    """Run ``fn()``, retrying Exceptions up to ``attempts`` times with backoff.

    Sleeps ``min(max_delay, base_delay * backoff**(attempt-1))`` between
    attempts, calling ``on_retry(attempt, exc)`` before each sleep. When the
    attempts run out, or ``retry_on(exc)`` returns False (refuse to retry),
    the last exception is re-raises unchanged. ``retry_on`` defaults to None,
    meaning retry every exception.
    """
    for attempt in range(1, attempts + 1):
        try:
            return fn()
        except Exception as e:
            # Exhausted, or the caller refuses this failure: surface it, do
            # not burn more attempts on something retrying cannot fix.
            if attempt == attempts or (retry_on is not None and not retry_on(e)):
                raise
            delay = min(max_delay, base_delay * backoff ** (attempt - 1))
            if on_retry is not None:
                on_retry(attempt, e)
            # Module-qualified so callers (and tests) can patch time.sleep.
            time.sleep(delay)
