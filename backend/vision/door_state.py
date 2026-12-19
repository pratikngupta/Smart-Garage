"""Evidence-based garage door state machine.

Pure Python by constraint: no cv2, no numpy, no MQTT imports, so the
machine can be tested exhaustively without images or a broker.

This is Task 1 of the robust-door-state plan: configuration and terminal
confirmation. Miss handling landed as Task 2; command/intent fusion landed
as Task 3; stall detection and camera health landed as Task 4.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, fields
from typing import Any

STATE_NAMES = ("CLOSED", "OPENING", "OPEN", "CLOSING", "STALLED", "UNKNOWN", "FAULT")

_HA_STATE_BY_DOOR_STATE = {
    "CLOSED": "closed",
    "OPEN": "open",
    "OPENING": "opening",
    "CLOSING": "closing",
    # A door stopped mid-travel is not closed: STALLED publishes "open".
    "STALLED": "open",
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
        """Build from a calibration.json mapping; absent keys keep defaults.

        Raises ValueError when the merged configuration misorders the stall
        invariant: ``stall_frames`` must exceed both confirmation runs, or a
        door commanded open that never moves could report STALLED before the
        terminal confirmation runs complete. A misconfiguration must be loud
        at load time, never silently clamped.
        """
        known = {f.name for f in fields(cls)}
        overrides = {k: v for k, v in calib.items() if k in known and v is not None}
        config = cls(**overrides)
        if not (
            config.stall_frames
            > config.confirm_closed_frames
            and config.stall_frames > config.confirm_open_frames
        ):
            raise ValueError(
                "stall_frames must exceed both confirm_closed_frames and "
                f"confirm_open_frames, got stall_frames={config.stall_frames}, "
                f"confirm_closed_frames={config.confirm_closed_frames}, "
                f"confirm_open_frames={config.confirm_open_frames}"
            )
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
    """Operator intent, consumed by ``update()`` as the command branch."""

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
        self._stale = False
        self._degraded = False
        self._stall_count = 0
        # Rolling validity of the last health_window observations, oldest
        # first; drives detection_rate and health-based degradation.
        self._health: deque[bool] = deque(maxlen=self._config.health_window)
        self._last_valid_pct: float | None = None
        self._last_confirmed_at: float | None = None
        self._last_confirmed_ha_state: str | None = None
        self._fault: str | None = None
        # The active command window: when it opened, which direction it
        # expects, and whether vision has corroborated the commanded move.
        self._commanded_at: float | None = None
        self._command_direction: str | None = None
        self._command_confirmed = False

    def update(
        self,
        observation: Observation,
        command: Command | None = None,
    ) -> DoorState:
        self._record_health(observation)

        if command is not None:
            self._apply_command(command)

        if (
            not observation.valid
            or not observation.camera_ok
            or observation.position_pct is None
        ):
            if self._command_window_open():
                return self._handle_miss_in_command_window(observation.now)
            return self._handle_miss(observation.now)

        self._miss_count = 0
        self._stale = False
        self._degraded = False
        pct = observation.position_pct

        # Terminal confirmation runs. Deadband comparisons are inclusive: a
        # position exactly on the deadband counts as closed/open.
        # A commanded opening that vision has not corroborated yet is in
        # progress: the first seconds of travel sit inside the closed
        # deadband, and confirming closed there would latch CLOSED into a
        # door that is on its way up (and cancel fast polling with it).
        opening_unconfirmed = (
            self._command_window_open() and self._command_direction == "opening"
        )
        if pct <= self._config.closed_deadband_percent:
            if opening_unconfirmed:
                self._closed_run = 0
            else:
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
            if not self._command_confirmed:
                # A corroborated command window keeps its confirmed status
                # across subsequent motion frames.
                self._confirmed = False
            reason = "motion_observed"

        # Command corroboration: a valid mid-travel frame showing movement
        # beyond the motion deadband corroborates an open, unconfirmed
        # command window. The mid-travel requirement keeps a sub-deadband
        # wobble near a terminal from confirming the move and suppressing
        # the fault.
        if (
            mid_travel
            and self._commanded_at is not None
            and not self._command_confirmed
            and self._last_valid_pct is not None
            and abs(pct - self._last_valid_pct)
            > self._config.motion_deadband_percent
        ):
            self._command_confirmed = True
            self._confirmed = True
            reason = "command_corroborated"

        reason = self._track_stall(pct, reason)

        if self._closed_run >= self._config.confirm_closed_frames:
            self._state = "CLOSED"
            self._confirmed = True
            self._last_confirmed_at = observation.now
            self._last_confirmed_ha_state = "closed"
            self._closed_run = 0
            # A confirmed terminal state clears any fault and closes the
            # command window: the move it tracked is over.
            self._fault = None
            self._clear_command_window()
            reason = "closed_confirmed"
        elif self._open_run >= self._config.confirm_open_frames:
            self._state = "OPEN"
            self._confirmed = True
            self._last_confirmed_at = observation.now
            self._last_confirmed_ha_state = "open"
            self._open_run = 0
            self._fault = None
            self._clear_command_window()
            reason = "open_confirmed"

        self._last_valid_pct = pct
        if self._command_window_expired(observation.now):
            return self._raise_command_fault()
        return self._snapshot(reason)

    def _apply_command(self, command: Command) -> None:
        """Open, replace, or close the command window from operator intent.

        A directed command enters its moving state immediately — no Home
        Assistant regression during motor startup — flagged unconfirmed until
        vision corroborates. A toggle infers its direction from the machine's
        own believed state; when that is not inferable, no expected direction
        is recorded and vision alone decides. Any command clears an existing
        fault.
        """
        self._fault = None
        if command.kind == "stop":
            self._clear_command_window()
            return
        direction = command.direction
        if command.kind == "trigger" and direction is None:
            direction = {"CLOSED": "opening", "OPEN": "closing"}.get(
                self._state
            )
        if direction not in ("opening", "closing"):
            # Not inferable: leave any existing window untouched and rely on
            # vision alone.
            return
        self._commanded_at = command.at
        self._command_direction = direction
        self._command_confirmed = False
        self._state = "OPENING" if direction == "opening" else "CLOSING"
        self._confirmed = False

    def _command_window_open(self) -> bool:
        """True while a commanded move is open and not yet corroborated."""
        return self._commanded_at is not None and not self._command_confirmed

    def _command_window_expired(self, now: float) -> bool:
        return (
            self._commanded_at is not None
            and not self._command_confirmed
            and now - self._commanded_at >= self._config.travel_timeout_sec
        )

    def _clear_command_window(self) -> None:
        self._commanded_at = None
        self._command_direction = None
        self._command_confirmed = False

    def _raise_command_fault(self) -> DoorState:
        """FAULT means exactly one thing: a move was commanded, never observed."""
        self._state = "FAULT"
        self._fault = "commanded_move_not_observed"
        self._confirmed = False
        self._stale = False
        self._degraded = False
        self._clear_command_window()
        return self._snapshot("command_timeout")

    def _handle_miss_in_command_window(self, now: float) -> DoorState:
        """A miss inside an open command window holds the moving state.

        The hold/degrade/UNKNOWN ladder is suspended here: a vision miss
        during a commanded move is evidence the door is still moving, not
        evidence it arrived. The hold ends in corroboration, a confirmed
        terminal, or the travel timeout raising a fault.
        """
        if (
            self._commanded_at is not None
            and now - self._commanded_at >= self._config.travel_timeout_sec
        ):
            return self._raise_command_fault()
        self._closed_run = 0
        self._open_run = 0
        self._stale = True
        self._degraded = False
        return self._snapshot("command_window_hold")

    def _handle_miss(self, now: float) -> DoorState:
        """Hold, then degrade, then fall back to UNKNOWN across misses.

        Kept as its own method so Task 3 can gate it: while a commanded
        travel window is open, the caller holds the moving state instead of
        calling this. A miss never fabricates a position — held and degraded
        output carries the last seen position, or None if there never was one.
        """
        self._miss_count += 1
        self._closed_run = 0
        self._open_run = 0

        if self._state == "FAULT":
            # FAULT persists across misses: only a new command or a
            # confirmed terminal clears it, so the ladder must not drop it
            # to UNKNOWN while leaving the fault flag populated.
            self._stale = True
            self._degraded = False
            return self._snapshot("miss_fault_hold")

        if self._miss_count < self._config.miss_hold_frames and (
            self._state != "UNKNOWN"
        ):
            # Hold: keep reporting the last state, flagged stale.
            self._stale = True
            self._degraded = False
            return self._snapshot("miss_hold")

        # Past the hold window the tag is persistently lost. The marker
        # only sits in view for the lower part of travel -- a shut door has
        # it on the 0% line -- so a lost tag means the door is not closed:
        # report open, the safe direction, rather than holding closed or
        # dropping to unknown. A door on its way up that loses its tag has
        # risen past the view ceiling; a confirmed-closed door that loses
        # its tag has left the closed position.
        if self._state == "CLOSED" or (
            self._state == "OPENING"
            and (
                self._last_valid_pct is None
                or self._last_valid_pct > self._config.closed_deadband_percent
            )
        ):
            self._state = "OPEN"
            self._confirmed = True
            self._last_confirmed_at = now
            self._last_confirmed_ha_state = "open"
            self._clear_command_window()
            self._stale = True
            self._degraded = True
            return self._snapshot("lost_tag_reported_open")

        if self._confirmed:
            # Beyond the hold window: a previously confirmed terminal state
            # is kept but flagged degraded rather than dropped to UNKNOWN.
            self._stale = False
            self._degraded = True
            return self._snapshot("miss_degraded")

        self._state = "UNKNOWN"
        self._stale = False
        self._degraded = False
        return self._snapshot("miss_unknown")

    def _track_stall(self, pct: float, reason: str) -> str:
        """Count flat frames in a moving state; enter STALLED at the limit.

        A frame is flat when its position changed by at most
        ``stall_delta_percent`` from the previous valid position. Entering
        STALLED closes an open command window with NO fault: the move was
        observed, it just stopped, so the "commanded but never seen"
        expectation is void. Any state outside OPENING/CLOSING resets the
        count, and terminal confirmation later in ``update()`` still wins
        over a stall in the same frame.
        """
        if self._state not in ("OPENING", "CLOSING"):
            self._stall_count = 0
            return reason
        if self._command_window_open() and (
            pct <= self._config.closed_deadband_percent
            or pct >= self._config.open_deadband_percent
        ):
            # Motor-startup grace: flat frames inside a terminal deadband
            # during an unconfirmed commanded move are the opener taking
            # up, not a stall. At 0.3s polling a slow start keeps the
            # marker in the deadband for ~1.5s; counting those flat frames
            # entered STALLED (which publishes open and clears the command
            # window) and the next deadband frames then confirmed CLOSED
            # on a door that was on its way up.
            self._stall_count = 0
            return reason
        if (
            self._last_valid_pct is not None
            and abs(pct - self._last_valid_pct)
            <= self._config.stall_delta_percent
        ):
            self._stall_count += 1
        else:
            self._stall_count = 0
        if self._stall_count >= self._config.stall_frames:
            self._state = "STALLED"
            self._stall_count = 0
            self._clear_command_window()
            return "stalled"
        return reason

    def _record_health(self, observation: Observation) -> None:
        """Append this observation's validity to the rolling health window."""
        self._health.append(
            observation.valid
            and observation.camera_ok
            and observation.position_pct is not None
        )

    def _detection_rate(self) -> float:
        """Valid fraction of the health window; 1.0 before anything is seen."""
        if not self._health:
            return 1.0
        return sum(self._health) / len(self._health)

    def _health_degraded(self) -> bool:
        """True once a FULL window of observations falls below the minimum.

        A partial window must not degrade: early frames carry too little
        evidence. The miss ladder has no dependency on health at all; the
        real constraint is that degradation requires a full window, as
        test_valid_frame_clears_stale_and_degraded pins (8 observations at
        rate 0.5 stay degraded=False).
        """
        maxlen = self._health.maxlen
        if not maxlen or len(self._health) < maxlen:
            return False
        return self._detection_rate() < self._config.min_detection_rate

    def _snapshot(self, reason: str) -> DoorState:
        motion = {
            "OPENING": "opening",
            "CLOSING": "closing",
            "STALLED": "stalled",
        }.get(self._state, "still")
        ha_state = _HA_STATE_BY_DOOR_STATE.get(self._state)
        if self._state == "FAULT":
            # A faulted command keeps the last confirmed HA state rather
            # than dropping to unknown.
            ha_state = self._last_confirmed_ha_state
        return DoorState(
            state=self._state,
            ha_state=ha_state,
            position_pct=(
                None
                if self._last_valid_pct is None
                else int(round(self._last_valid_pct))
            ),
            motion=motion,
            confirmed=self._confirmed,
            stale=self._stale,
            degraded=self._degraded or self._health_degraded(),
            fault=self._fault,
            last_confirmed_at=self._last_confirmed_at,
            detection_rate=self._detection_rate(),
            reason=reason,
        )
