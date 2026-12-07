"""Evidence-based garage door state machine.

Pure Python by constraint: no cv2, no numpy, no MQTT imports, so the
machine can be tested exhaustively without images or a broker.

This is Task 1 of the robust-door-state plan: configuration and terminal
confirmation only. Miss handling (Task 2), command/intent fusion (Task 3)
and stall/health reporting (Task 4) land in this module as marked stubs.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

STATE_NAMES = ("CLOSED", "OPENING", "OPEN", "CLOSING", "STALLED", "UNKNOWN", "FAULT")

_HA_STATE_BY_DOOR_STATE = {
    "CLOSED": "closed",
    "OPEN": "open",
    "OPENING": "opening",
    "CLOSING": "closing",
    "UNKNOWN": None,
}


@dataclass(frozen=True)
class DoorStateConfig:
    """Tunables for the state machine, sourced from calibration.json."""

    closed_deadband_percent: float = 3.0
    open_deadband_percent: float = 95.0
    confirm_closed_frames: int = 3
    confirm_open_frames: int = 2
    miss_hold_frames: int = 4
    travel_timeout_sec: float = 45.0
    stall_frames: int = 5
    stall_delta_percent: float = 1.0
    health_window: int = 20
    min_detection_rate: float = 0.6
    motion_deadband_percent: float = 1.0

    @classmethod
    def from_calibration(cls, calib: Mapping[str, Any]) -> DoorStateConfig:
        """Build from a calibration.json mapping; absent keys keep defaults."""
        known = {f.name for f in fields(cls)}
        overrides = {k: v for k, v in calib.items() if k in known and v is not None}
        return cls(**overrides)


@dataclass(frozen=True)
class Observation:
    """One frame's worth of evidence handed to the machine."""

    valid: bool
    position_pct: float | None
    camera_ok: bool = True
    now: float = 0.0


@dataclass(frozen=True)
class Command:
    """Operator intent. Task 1 defines the shape; Task 3 consumes it."""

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
        self._miss_count = 0
        self._last_valid_pct: float | None = None
        self._last_confirmed_at: float | None = None

    def update(
        self,
        observation: Observation,
        command: Command | None = None,
    ) -> DoorState:
        # Task 3 (intent fusion) consumes ``command`` here: directed commands
        # and toggle notifications open a travel window. Task 1 ignores it.

        if (
            not observation.valid
            or not observation.camera_ok
            or observation.position_pct is None
        ):
            # Task 2 (miss handling) owns recovery: hold the current state
            # while miss_count < miss_hold_frames, then degrade or fall back
            # to UNKNOWN. Task 1 only counts the miss and breaks any
            # in-progress confirmation run.
            self._miss_count += 1
            self._closed_run = 0
            self._open_run = 0
            return self._snapshot("miss")

        self._miss_count = 0
        pct = observation.position_pct

        # Terminal confirmation runs. Deadband comparisons are inclusive: a
        # position exactly on the deadband counts as closed/open.
        if pct <= self._config.closed_deadband_percent:
            self._closed_run += 1
            self._open_run = 0
        elif pct >= self._config.open_deadband_percent:
            self._open_run += 1
            self._closed_run = 0
        else:
            # Mid-travel: neither terminal run survives the frame.
            self._closed_run = 0
            self._open_run = 0

        # Mid-travel entry: a single frame shows movement beyond the motion
        # deadband. Requires (1) a previous valid position as baseline,
        # (2) the new position outside both terminal deadbands — a frame
        # still inside closed_deadband_percent is not mid-travel even if the
        # delta exceeds motion_deadband_percent — and (3) the delta itself.
        # There is no confirmed-terminal precondition: a bridge restart with
        # the door mid-travel must report motion, not stay UNKNOWN.
        reason = "awaiting_confirmation"
        mid_travel = (
            self._config.closed_deadband_percent
            < pct
            < self._config.open_deadband_percent
        )
        if (
            mid_travel
            and self._last_valid_pct is not None
            and abs(pct - self._last_valid_pct)
            > self._config.motion_deadband_percent
        ):
            self._state = "OPENING" if pct > self._last_valid_pct else "CLOSING"
            self._confirmed = False
            reason = "motion_observed"

        # Task 4 (stall detection) inspects movement continuity here: a
        # moving state whose position barely changes for stall_frames
        # consecutive frames goes to STALLED.

        if self._closed_run >= self._config.confirm_closed_frames:
            self._state = "CLOSED"
            self._confirmed = True
            self._last_confirmed_at = observation.now
            self._closed_run = 0
            reason = "closed_confirmed"
        elif self._open_run >= self._config.confirm_open_frames:
            self._state = "OPEN"
            self._confirmed = True
            self._last_confirmed_at = observation.now
            self._open_run = 0
            reason = "open_confirmed"

        self._last_valid_pct = pct
        return self._snapshot(reason)

    def _snapshot(self, reason: str) -> DoorState:
        motion = {"OPENING": "opening", "CLOSING": "closing"}.get(
            self._state, "still"
        )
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
            stale=False,  # Task 2 marks stale while holding across misses.
            degraded=False,  # Task 4 marks degraded on low detection rate.
            fault=None,  # Task 3 raises faults for unobserved commands.
            last_confirmed_at=self._last_confirmed_at,
            detection_rate=1.0,  # Task 4 computes the rolling detection rate.
            reason=reason,
        )
