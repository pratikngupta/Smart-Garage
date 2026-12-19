"""Simple, evidence-based garage door state machine.

Pure Python by constraint: no cv2, no numpy, no MQTT imports, so the
machine can be tested exhaustively without images or a broker.

Physical model
--------------
The camera watches an ArUco marker on the garage door:
- When the door is CLOSED, the marker sits in view at the 0% floor deadband.
- When the door is PARTIALLY OPEN, the marker is visible between deadbands.
- When the door is FULLY OPEN, the marker is either at >= open_deadband or
  has rolled up out of the camera's field of view (missing tag on a working
  camera).

Rules
-----
1. Camera error (``camera_ok=False``): hold state, flag ``stale=True``.
   Never fabricate open or closed from a dead camera.
2. Tag visible in closed deadband (``pct <= closed_deadband_percent``):
   confirm ``CLOSED`` (0%) after ``confirm_closed_frames`` consecutive frames
   (default 1 — ArUco ID #0 + plausibility checks make false closed frames
   negligible, and 1 frame avoids multi-minute delays at 30s idle polling),
   unless inside the brief motor-startup grace window after an OPEN command.
3. Tag visible in open deadband (``pct >= open_deadband_percent``):
   confirm ``OPEN`` (100%) after ``confirm_open_frames`` consecutive frames.
4. Tag visible mid-travel:
   - Moving beyond ``motion_deadband_percent`` -> ``OPENING`` or ``CLOSING``.
   - Steady for ``settle_sec`` seconds -> ``OPEN`` at the observed percentage
     (time-based so cached camera frames during fast polling don't prematurely
     settle and cancel fast polling).
5. Tag missing on a working camera (``camera_ok=True, valid=False``):
   - During the brief grace window after a CLOSE command (door descending
     from ceiling out of view), hold ``CLOSING``.
   - Otherwise hold current state for ``miss_hold_frames - 1`` frames to
     absorb transient glare/blur/occlusion, then report ``OPEN`` (100%).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

STATE_NAMES = ("CLOSED", "OPENING", "OPEN", "CLOSING", "UNKNOWN")

_HA_STATE_BY_DOOR_STATE = {
    "CLOSED": "closed",
    "OPEN": "open",
    "OPENING": "opening",
    "CLOSING": "closing",
    "UNKNOWN": None,
}


@dataclass(frozen=True)
class DoorStateConfig:
    """Tunables for the door state machine, sourced from calibration.json."""

    closed_deadband_percent: float = 3.0
    open_deadband_percent: float = 95.0
    confirm_closed_frames: int = 1
    confirm_open_frames: int = 1
    miss_hold_frames: int = 4
    motion_deadband_percent: float = 2.0
    settle_sec: float = 5.0
    open_grace_sec: float = 10.0
    close_grace_sec: float = 15.0
    health_window: int = 20
    min_detection_rate: float = 0.6

    @classmethod
    def from_calibration(cls, calib: Mapping[str, Any]) -> DoorStateConfig:
        """Build from a calibration.json mapping; unknown keys are ignored."""
        known = {f.name for f in fields(cls)}
        overrides = {k: v for k, v in calib.items() if k in known and v is not None}
        config = cls(**overrides)
        if not (0.0 <= config.closed_deadband_percent < config.open_deadband_percent <= 100.0):
            raise ValueError(
                "Deadbands must satisfy 0 <= closed_deadband_percent < "
                f"open_deadband_percent <= 100, got closed={config.closed_deadband_percent}, "
                f"open={config.open_deadband_percent}"
            )
        for name in ("confirm_closed_frames", "confirm_open_frames", "miss_hold_frames", "health_window"):
            val = getattr(config, name)
            if not isinstance(val, int) or val < 1:
                raise ValueError(f"{name} must be a positive int, got {val!r}")
        if config.settle_sec < 0:
            raise ValueError(f"settle_sec must be non-negative, got {config.settle_sec!r}")
        return config


@dataclass(frozen=True)
class Observation:
    """One frame's worth of evidence handed to the machine."""

    valid: bool
    position_pct: float | None
    camera_ok: bool = True
    now: float = 0.0


@dataclass(frozen=True)
class Command:
    """Operator intent, consumed by ``update()``."""

    kind: str  # "open" | "close" | "stop" | "trigger"
    direction: str | None = None  # "opening" | "closing" | None
    at: float = 0.0


@dataclass(frozen=True)
class DoorState:
    """The machine's full output for one frame; the bridge publishes this."""

    state: str = "UNKNOWN"
    ha_state: str | None = None
    position_pct: int | None = None
    motion: str = "still"
    confirmed: bool = False
    stale: bool = False
    degraded: bool = False
    fault: str | None = None
    last_confirmed_at: float | None = None
    detection_rate: float = 1.0
    reason: str = ""


class DoorStateMachine:
    """Turns a stream of Observations into DoorStates.

    Deterministic given the same input sequence; the clock comes from each
    Observation's ``now``, never from the wall clock.
    """

    def __init__(self, config: DoorStateConfig):
        self._config = config
        self.reset()

    def reset(self) -> None:
        self._state = "UNKNOWN"
        self._confirmed = False
        self._closed_run = 0
        self._open_run = 0
        self._flat_since: float | None = None
        self._miss_count = 0
        self._stale = False
        self._health: deque[bool] = deque(maxlen=self._config.health_window)
        self._last_valid_pct: float | None = None
        self._last_confirmed_at: float | None = None
        # Short grace window for motor startup (opening) or descending from
        # the ceiling blind spot (closing).
        self._command_direction: str | None = None
        self._command_until: float = 0.0

    def update(
        self,
        observation: Observation,
        command: Command | None = None,
    ) -> DoorState:
        now = observation.now

        if command is not None:
            self._apply_command(command)

        if not observation.camera_ok:
            self._health.append(False)
            self._stale = True
            return self._snapshot("camera_error")

        if not observation.valid or observation.position_pct is None:
            self._health.append(False)
            return self._handle_tag_missing(now)

        self._health.append(True)
        return self._handle_tag_visible(observation.position_pct, now)

    def _apply_command(self, command: Command) -> None:
        if command.kind == "stop":
            self._clear_command()
            return

        direction = command.direction
        if command.kind == "trigger" and direction is None:
            direction = {"CLOSED": "opening", "OPEN": "closing"}.get(self._state)

        if direction == "opening":
            self._state = "OPENING"
            self._confirmed = False
            self._command_direction = "opening"
            self._command_until = command.at + self._config.open_grace_sec
            self._closed_run = 0
            self._open_run = 0
            self._flat_since = None
        elif direction == "closing":
            self._state = "CLOSING"
            self._confirmed = False
            self._command_direction = "closing"
            self._command_until = command.at + self._config.close_grace_sec
            self._closed_run = 0
            self._open_run = 0
            self._flat_since = None
            self._miss_count = 0

    def _clear_command(self) -> None:
        self._command_direction = None
        self._command_until = 0.0

    def _in_open_grace(self, now: float) -> bool:
        return self._command_direction == "opening" and now < self._command_until

    def _in_close_grace(self, now: float) -> bool:
        return self._command_direction == "closing" and now < self._command_until

    def _handle_tag_missing(self, now: float) -> DoorState:
        self._closed_run = 0
        self._open_run = 0
        self._flat_since = None
        self._miss_count += 1

        if self._in_close_grace(now):
            self._stale = True
            return self._snapshot("closing_grace_hold")

        if self._miss_count < self._config.miss_hold_frames:
            self._stale = True
            return self._snapshot("miss_hold")

        # Working camera with no tag past the hold window: the door is not
        # closed (marker has rolled up out of view). Report OPEN at 100%.
        self._state = "OPEN"
        self._confirmed = True
        self._last_valid_pct = 100.0
        self._last_confirmed_at = now
        self._stale = False
        self._clear_command()
        return self._snapshot("tag_missing_open")

    def _handle_tag_visible(self, pct: float, now: float) -> DoorState:
        self._miss_count = 0
        self._stale = False
        prev_pct = self._last_valid_pct
        self._last_valid_pct = pct

        if pct <= self._config.closed_deadband_percent:
            self._open_run = 0
            self._flat_since = None
            if self._in_open_grace(now):
                self._closed_run = 0
                return self._snapshot("opening_grace_hold")

            self._closed_run += 1
            if self._closed_run >= self._config.confirm_closed_frames:
                self._state = "CLOSED"
                self._confirmed = True
                self._last_valid_pct = 0.0
                self._last_confirmed_at = now
                self._clear_command()
                return self._snapshot("closed_confirmed")

            return self._snapshot("awaiting_closed_confirmation")

        if pct >= self._config.open_deadband_percent:
            self._closed_run = 0
            self._flat_since = None
            self._clear_command()
            self._open_run += 1
            if self._open_run >= self._config.confirm_open_frames:
                self._state = "OPEN"
                self._confirmed = True
                self._last_valid_pct = 100.0
                self._last_confirmed_at = now
                return self._snapshot("open_confirmed")

            return self._snapshot("awaiting_open_confirmation")

        # Mid-travel: between closed_deadband_percent and open_deadband_percent.
        self._closed_run = 0
        self._open_run = 0
        self._clear_command()

        if (
            prev_pct is not None
            and abs(pct - prev_pct) > self._config.motion_deadband_percent
        ):
            self._flat_since = None
            self._state = "OPENING" if pct > prev_pct else "CLOSING"
            self._confirmed = False
            return self._snapshot("motion_observed")

        if self._flat_since is None:
            self._flat_since = now
        if now - self._flat_since >= self._config.settle_sec:
            self._state = "OPEN"
            self._confirmed = True
            self._last_confirmed_at = now
            return self._snapshot("mid_travel_open")

        return self._snapshot("mid_travel_settling")

    def _detection_rate(self) -> float:
        if not self._health:
            return 1.0
        return sum(self._health) / len(self._health)

    def _health_degraded(self) -> bool:
        maxlen = self._health.maxlen
        if not maxlen or len(self._health) < maxlen:
            return False
        return self._detection_rate() < self._config.min_detection_rate

    def _snapshot(self, reason: str) -> DoorState:
        motion = {
            "OPENING": "opening",
            "CLOSING": "closing",
        }.get(self._state, "still")
        return DoorState(
            state=self._state,
            ha_state=_HA_STATE_BY_DOOR_STATE.get(self._state),
            position_pct=(
                None
                if self._last_valid_pct is None
                else int(round(self._last_valid_pct))
            ),
            motion=motion,
            confirmed=self._confirmed,
            stale=self._stale,
            degraded=self._health_degraded(),
            fault=None,
            last_confirmed_at=self._last_confirmed_at,
            detection_rate=self._detection_rate(),
            reason=reason,
        )
