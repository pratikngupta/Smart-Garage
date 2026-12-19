"""Median-window position estimator.

Pure Python by constraint: no cv2, no numpy, no MQTT imports, so the estimator
is testable without images or a broker.

A wild single detection is rejected by the median rather than by a threshold or
a state machine, which is why this replaces DetectionSmoother's last-good hold.
An unseen marker pushes None: that is "no observation", so it enters neither the
window nor a reset of it.
"""

from __future__ import annotations

from collections import deque
from statistics import median


class PositionEstimator:
    """Keeps the last ``window`` valid positions and reports their median."""

    def __init__(self, window: int = 1) -> None:
        self._window: deque = deque(maxlen=window)

    def push(self, position_pct: float | None) -> int | None:
        """Record one observation and return the median of the valid window.

        Returns None when no valid position has been seen yet.

        The returned median has no age bound: a permanently blind camera keeps
        yielding the last window's median. Callers must apply their own
        give-up policy (as DetectionSmoother.miss_threshold did) rather than
        trusting an indefinitely held estimate.
        """
        if position_pct is not None:
            self._window.append(position_pct)
        if not self._window:
            return None
        return int(round(median(self._window)))

    def reset(self) -> None:
        """Drop all remembered positions."""
        self._window.clear()
