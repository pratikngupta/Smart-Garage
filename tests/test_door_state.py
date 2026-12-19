# tests/test_door_state.py
from dataclasses import fields
from unittest import TestCase

from backend.vision.door_state import (
    Command,
    DoorStateConfig,
    DoorStateMachine,
    Observation,
)

# detector.py imports cv2/numpy; the defaults-agreement test skips when the
# import fails rather than erroring the suite on environments without them.
# Narrowed to ImportError so a genuine SyntaxError/NameError in detector.py
# fails the suite instead of silently skipping the drift guard.
try:
    from backend.vision.detector import DEFAULT_CALIBRATION

    _DETECTOR_IMPORT_ERROR = None
except ImportError as _exc:  # pragma: no cover - environment-dependent
    DEFAULT_CALIBRATION = None
    _DETECTOR_IMPORT_ERROR = _exc


def obs(valid=True, pct=None, camera_ok=True, now=0.0):
    return Observation(valid=valid, position_pct=pct, camera_ok=camera_ok, now=now)


class TerminalConfirmationTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs))
        self.now += 1.0
        return state

    def test_boots_unknown(self):
        state = self.feed(pct=0)
        assert state.state == "UNKNOWN"
        assert state.ha_state is None

    def test_three_closed_frames_confirm_closed(self):
        self.feed(pct=0)
        self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state == "CLOSED"
        assert state.ha_state == "closed"
        assert state.confirmed is True

    def test_two_closed_frames_are_not_enough(self):
        self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state == "UNKNOWN"

    def test_two_open_frames_confirm_open(self):
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=100)
        state = self.feed(pct=100)
        assert state.state == "OPEN"
        assert state.ha_state == "open"

    def test_boundary_at_closed_deadband_is_not_closed(self):
        # Deadband comparison is inclusive: pct == closed_deadband_percent
        # counts as closed; anything above it does not.
        self.feed(pct=3.0)
        self.feed(pct=3.0)
        state = self.feed(pct=3.0)
        assert state.state == "CLOSED"

        other = DoorStateMachine(DoorStateConfig())
        now = 0.0
        for _ in range(3):
            state = other.update(obs(pct=3.1, now=now))
            now += 1.0
        assert state.state != "CLOSED"
        assert state.confirmed is False

    def test_invalid_frame_breaks_confirmation(self):
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(valid=False, pct=None)
        state = self.feed(pct=0)
        assert state.state != "CLOSED"
        assert state.confirmed is False

    def test_mid_travel_frame_resets_closed_run(self):
        self.feed(pct=0)
        self.feed(pct=0)
        state = self.feed(pct=50)
        # A mid-travel frame beyond the motion deadband enters OPENING on
        # its own; the spec has no confirmed-terminal precondition.
        assert state.state == "OPENING"

        # The mid-travel frame reset the closed-frame counter: two further
        # closed frames are not enough to confirm.
        self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state != "CLOSED"
        assert state.confirmed is False


class MotionEntryTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs))
        self.now += 1.0
        return state

    def test_motion_from_confirmed_closed_enters_opening(self):
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=0)  # CLOSED confirmed
        state = self.feed(pct=50)
        assert state.state == "OPENING"
        assert state.ha_state == "opening"
        assert state.confirmed is False

    def test_motion_from_confirmed_open_enters_closing(self):
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=100)
        self.feed(pct=100)  # OPEN confirmed
        state = self.feed(pct=50)
        assert state.state == "CLOSING"
        assert state.ha_state == "closing"
        assert state.confirmed is False

    def test_frame_inside_closed_deadband_does_not_enter_opening(self):
        # Flap guard: from a confirmed CLOSED at pct=0, a frame at 2.9 is
        # still inside closed_deadband_percent=3.0, so it is not mid-travel
        # even though the delta exceeds motion_deadband_percent.
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(pct=0)  # CLOSED confirmed
        state = self.feed(pct=2.9)
        assert state.state != "OPENING"
        assert state.ha_state != "opening"


class MissHandlingTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs))
        self.now += 1.0
        return state

    def confirm_closed(self):
        for _ in range(3):
            self.feed(pct=0)

    def feed_misses(self, count):
        """Feed ``count`` invalid observations; return the last DoorState."""
        state = self.feed(valid=False, pct=None)
        for _ in range(count - 1):
            state = self.feed(valid=False, pct=None)
        return state

    def test_miss_holds_last_state_as_stale(self):
        self.confirm_closed()
        state = self.feed(valid=False, pct=None)
        assert state.state == "CLOSED"
        assert state.stale is True
        assert state.confirmed is True

    def test_miss_beyond_hold_degrades_but_keeps_state(self):
        self.confirm_closed()
        state = self.feed_misses(4)  # miss_hold_frames default is 4
        assert state.state == "CLOSED"
        assert state.degraded is True
        assert state.ha_state == "closed"

    def test_miss_without_confirmed_state_goes_unknown(self):
        state = self.feed_misses(4)
        assert state.state == "UNKNOWN"
        assert state.ha_state is None
        assert state.position_pct is None

    def test_valid_frame_clears_stale_and_degraded(self):
        self.confirm_closed()
        self.feed_misses(4)
        state = self.feed(pct=0)
        assert state.stale is False
        assert state.degraded is False

    def test_miss_never_produces_a_position(self):
        # The machine must never fabricate a position it did not see: the
        # last seen value is 0 here, so held/degraded output stays 0, not 100.
        self.confirm_closed()
        state = self.feed(valid=False, pct=None)  # held, stale
        assert state.position_pct == 0
        assert state.position_pct != 100
        state = self.feed_misses(3)  # degraded
        assert state.position_pct == 0
        assert state.position_pct != 100

    def test_miss_during_unconfirmed_motion_goes_unknown(self):
        # Pins the Task 2 fallback that Task 3 gates: vision-only motion
        # enters OPENING unconfirmed, and misses past the hold window fall
        # to UNKNOWN because nothing confirmed the move. Only a commanded
        # move (see CommandHandlingTests) is held inside an open window.
        self.confirm_closed()
        self.feed(pct=50)  # motion entry -> OPENING, unconfirmed
        state = self.feed_misses(4)
        assert state.state == "UNKNOWN"
        assert state.confirmed is False

    def test_valid_frame_resets_miss_counter(self):
        # 2 misses, 1 valid frame, 3 misses must still hold: the valid frame
        # resets the miss counter, so the ladder has not reached the end of
        # the hold window. Without the reset this would degrade.
        self.confirm_closed()
        self.feed_misses(2)
        self.feed(pct=0)
        state = self.feed_misses(3)
        assert state.state == "CLOSED"
        assert state.degraded is False
        assert state.stale is True


class CommandHandlingTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, command=None, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs), command)
        self.now += 1.0
        return state

    def confirm_closed(self):
        for _ in range(3):
            self.feed(pct=0)

    def directed_open(self):
        """Confirm CLOSED, then issue a directed open on the next frame."""
        self.confirm_closed()
        return self.feed(command=Command("open", "opening", self.now), pct=0)

    def feed_misses(self, count):
        """Feed ``count`` invalid observations; return the last DoorState."""
        state = self.feed(valid=False, pct=None)
        for _ in range(count - 1):
            state = self.feed(valid=False, pct=None)
        return state

    def drive_to_fault(self):
        """Feed misses until the travel timeout raises the fault."""
        for _ in range(60):
            state = self.feed(valid=False, pct=None)
            if state.state == "FAULT":
                return state
        raise AssertionError("travel timeout never raised a fault")

    def test_directed_open_enters_unconfirmed_opening(self):
        state = self.directed_open()
        assert state.state == "OPENING"
        assert state.confirmed is False
        assert state.ha_state == "opening"

    def test_corroboration_confirms_the_move(self):
        self.directed_open()
        state = self.feed(pct=30)
        assert state.state == "OPENING"
        assert state.confirmed is True

    def test_miss_during_commanded_move_holds_moving(self):
        # A vision miss during a commanded move is evidence the door is
        # still moving, not evidence it arrived: the miss ladder must not
        # fire inside the open window.
        self.directed_open()
        state = self.feed_misses(4)
        assert state.state == "OPENING"
        assert state.state != "UNKNOWN"

    def test_unobserved_move_raises_fault(self):
        self.directed_open()
        state = self.drive_to_fault()
        assert state.state == "FAULT"
        assert state.fault == "commanded_move_not_observed"
        # The fault persists until a new command or a confirmed terminal.
        state = self.feed(valid=False, pct=None)
        assert state.state == "FAULT"
        assert state.fault == "commanded_move_not_observed"

    def test_fault_persists_across_misses(self):
        # FAULT has no exit in the miss ladder: misses past the hold window
        # must not drop it to UNKNOWN while leaving the fault flag populated.
        self.directed_open()
        self.drive_to_fault()
        state = self.feed_misses(5)
        assert state.state == "FAULT"
        assert state.fault == "commanded_move_not_observed"

    def test_sub_deadband_wobble_does_not_corroborate(self):
        # A frame still inside the closed deadband is not mid-travel even
        # when the delta exceeds motion_deadband_percent: a wobble must not
        # confirm the commanded move and suppress the fault.
        self.directed_open()
        state = self.feed(pct=2.9)
        assert state.confirmed is False
        state = self.drive_to_fault()
        assert state.state == "FAULT"
        assert state.fault == "commanded_move_not_observed"

    def test_trigger_infers_direction_from_believed_state(self):
        self.confirm_closed()
        state = self.feed(command=Command("trigger", None, self.now), pct=0)
        assert state.state == "OPENING"
        assert state.confirmed is False
        assert state.ha_state == "opening"

    def test_trigger_without_inferable_direction_stays_vision_only(self):
        state = self.feed(command=Command("trigger", None, self.now), pct=0)
        assert state.state == "UNKNOWN"
        assert state.confirmed is False
        # Vision alone still works: motion entry and the normal miss ladder
        # apply, with no command window holding the state.
        state = self.feed(pct=50)
        assert state.state == "OPENING"
        state = self.feed_misses(4)
        assert state.state == "UNKNOWN"

    def test_stop_cancels_the_command_window(self):
        self.directed_open()
        self.feed(command=Command("stop", None, self.now), pct=0)
        # With the window cleared, misses follow the normal Task 2 ladder:
        # an unconfirmed OPENING degrades to UNKNOWN past the hold window.
        state = self.feed_misses(4)
        assert state.state == "UNKNOWN"

    def test_superseded_command_does_not_raise_fault(self):
        self.directed_open()
        state = self.feed(pct=30)  # door starts moving up
        assert state.fault is None
        self.feed(command=Command("close", "closing", self.now), pct=30)
        state = self.feed(pct=10)  # corroboration of closing
        assert state.state == "CLOSING"
        assert state.confirmed is True
        assert state.fault is None

    def test_fault_clears_on_new_command(self):
        self.directed_open()
        self.drive_to_fault()
        state = self.feed(command=Command("open", "opening", self.now), pct=0)
        assert state.fault is None
        assert state.state == "OPENING"

    def test_fault_clears_on_confirmed_terminal(self):
        self.directed_open()
        self.drive_to_fault()
        self.feed(pct=0)
        self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state == "CLOSED"
        assert state.confirmed is True
        assert state.fault is None


class StallDetectionTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, command=None, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs), command)
        self.now += 1.0
        return state

    def directed_open(self):
        """Confirm CLOSED, then issue a directed open on the next frame."""
        for _ in range(3):
            self.feed(pct=0)
        return self.feed(command=Command("open", "opening", self.now), pct=0)

    def feed_flat(self, count, pct):
        """Feed ``count`` identical valid frames; return the last state."""
        state = self.feed(pct=pct)
        for _ in range(count - 1):
            state = self.feed(pct=pct)
        return state

    def test_stall_after_flat_frames(self):
        self.directed_open()
        self.feed(pct=30)  # the door starts moving; command corroborated
        # stall_frames flat frames at pct=30.
        state = self.feed_flat(5, 30)
        assert state.state == "STALLED"
        # A door stopped mid-travel is not closed: STALLED publishes "open".
        assert state.ha_state == "open"
        assert state.motion == "stalled"

    def test_stall_needs_movement_below_threshold(self):
        self.directed_open()
        # More than stall_frames observations, each moving 5% > 1%.
        state = self.feed(pct=35)
        for pct in (40, 45, 50, 55, 60, 65):
            state = self.feed(pct=pct)
        assert state.state == "OPENING"
        assert state.state != "STALLED"


class CameraHealthTests(TestCase):
    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs))
        self.now += 1.0
        return state

    def feed_alternating(self, count):
        """Feed ``count`` observations, first valid, then alternating."""
        state = self.feed(pct=30)
        for i in range(1, count):
            valid = i % 2 == 0
            state = self.feed(valid=valid, pct=30 if valid else None)
        return state

    def test_detection_rate_below_minimum_degrades(self):
        # health_window observations, half invalid.
        state = self.feed_alternating(20)
        assert state.detection_rate == 0.5
        assert state.degraded is True

    def test_detection_rate_above_minimum_does_not_degrade(self):
        # 16 of 20 valid, misses never consecutive.
        state = self.feed(pct=30)
        for i in range(19):
            valid = i % 5 != 3
            state = self.feed(valid=valid, pct=30 if valid else None)
        assert state.detection_rate == 0.8
        assert state.degraded is False

    def test_unknown_yields_no_ha_state(self):
        state = self.feed(valid=False, pct=None)
        for _ in range(3):
            state = self.feed(valid=False, pct=None)
        assert state.state == "UNKNOWN"
        # UNKNOWN means the cover is unavailable: no HA state at all.
        assert state.ha_state is None

    def test_degraded_does_not_yield_none(self):
        for _ in range(3):
            self.feed(pct=0)  # CLOSED confirmed
        # 17 more observations (9 invalid, 8 valid, alternating) fill the
        # health window at 11/20 valid = 0.55 < 0.6 while the miss ladder
        # never reaches its hold window, so only health can degrade here.
        state = self.feed(valid=False, pct=None)
        for i in range(16):
            valid = i % 2 == 0
            state = self.feed(valid=valid, pct=0 if valid else None)
        assert state.state == "CLOSED"
        assert state.degraded is True
        # Degraded keeps the last known HA state; only UNKNOWN is None.
        assert state.ha_state == "closed"

    def test_miss_degradation_survives_recovery_while_health_low(self):
        # The two degradation sources compose: a recovered camera (one good
        # frame) must not silently clear a miss-induced degradation while
        # the health window is still below the minimum.
        for _ in range(3):
            self.feed(pct=0)  # CLOSED confirmed
        self.feed(valid=False, pct=None)
        self.feed(pct=0)
        for _ in range(15):  # the miss ladder degrades the confirmed CLOSED
            self.feed(valid=False, pct=None)
        state = self.feed(pct=0)  # camera recovers: one valid frame
        assert state.degraded is True
        assert state.ha_state == "closed"


class ConfigPlumbingTests(TestCase):
    def test_config_defaults_agree_with_calibration_defaults(self):
        # Guards against drift: every DoorStateConfig field must exist in
        # DEFAULT_CALIBRATION with the same value. Iterates the dataclass
        # fields, not a hardcoded list, so a renamed field fails here.
        if DEFAULT_CALIBRATION is None:
            self.skipTest(
                "DEFAULT_CALIBRATION not importable "
                f"(backend.vision.detector needs cv2/numpy): {_DETECTOR_IMPORT_ERROR}"
            )
        defaults = DoorStateConfig()
        for field in fields(DoorStateConfig):
            key = field.name
            assert key in DEFAULT_CALIBRATION, f"{key} missing from DEFAULT_CALIBRATION"
            assert DEFAULT_CALIBRATION[key] == getattr(defaults, key), (
                f"{key}: DEFAULT_CALIBRATION has {DEFAULT_CALIBRATION[key]!r}, "
                f"DoorStateConfig default is {getattr(defaults, key)!r}"
            )

    def test_from_calibration_overrides_defaults(self):
        config = DoorStateConfig.from_calibration({"confirm_closed_frames": 4})
        assert config.confirm_closed_frames == 4
        defaults = DoorStateConfig()
        for field in fields(DoorStateConfig):
            if field.name != "confirm_closed_frames":
                assert getattr(config, field.name) == getattr(defaults, field.name)

    def test_from_calibration_with_empty_mapping_uses_defaults(self):
        assert DoorStateConfig.from_calibration({}) == DoorStateConfig()

    def test_from_calibration_rejects_stall_frames_below_confirm_runs(self):
        # stall_frames=2 with default confirm runs (3 closed, 2 open) would
        # let a commanded door that never moves report STALLED before the
        # terminal confirmation runs complete.
        try:
            DoorStateConfig.from_calibration({"stall_frames": 2})
        except ValueError as exc:
            message = str(exc)
            assert "stall_frames" in message
            assert "2" in message
            assert "confirm_closed_frames" in message
            assert "3" in message
        else:
            raise AssertionError("expected ValueError for stall_frames=2")

    def test_from_calibration_rejects_confirm_run_above_stall_frames(self):
        # The mirror hazard: raising a confirm run above the default
        # stall_frames=5 misorders the same invariant.
        try:
            DoorStateConfig.from_calibration({"confirm_closed_frames": 6})
        except ValueError as exc:
            message = str(exc)
            assert "stall_frames" in message
            assert "5" in message
            assert "confirm_closed_frames" in message
            assert "6" in message
        else:
            raise AssertionError("expected ValueError for confirm_closed_frames=6")


class OpeningBlindSpotTests(TestCase):
    """Regression tests for the 2026-12-18 fully-open blind spot incident.

    The ArUco marker is only in view for the lower part of travel and the
    first seconds of opening sit inside the closed deadband. Two failure
    modes pinned here: a commanded opening must not be confirmed closed
    at the deadband, and a confirmed opening that loses its tag past the
    hold window must promote to open instead of falling back to
    closed/unknown.
    """

    def setUp(self):
        self.machine = DoorStateMachine(DoorStateConfig())
        self.now = 0.0

    def feed(self, command=None, **kwargs):
        state = self.machine.update(obs(now=self.now, **kwargs), command)
        self.now += 1.0
        return state

    def confirm_closed(self):
        for _ in range(3):
            self.feed(pct=0)

    def test_commanded_opening_not_confirmed_closed_at_deadband(self):
        # 20:49 incident: three 0% frames two seconds into a commanded
        # opening confirmed CLOSED and cancelled fast polling.
        self.confirm_closed()
        self.feed(command=Command("open", "opening", self.now), pct=0)
        state = self.feed(pct=0)
        state = self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state == "OPENING"
        assert state.confirmed is False
        assert state.ha_state == "opening"

    def test_corroborated_opening_lost_tag_promotes_to_open(self):
        # The marker leaves the view for the upper half of travel: a
        # persistently lost tag on a confirmed opening means the door
        # reached the top, not that it came back down.
        self.confirm_closed()
        self.feed(command=Command("open", "opening", self.now), pct=0)
        self.feed(pct=30)  # mid-travel corroboration -> confirmed OPENING
        for _ in range(3):
            state = self.feed(valid=False, pct=None)  # hold, stale
            assert state.state == "OPENING"
        state = self.feed(valid=False, pct=None)  # hold expired -> promote
        assert state.state == "OPEN"
        assert state.ha_state == "open"
        assert state.confirmed is True

    def test_unconfirmed_opening_lost_tag_still_unknown(self):
        # The promotion stays gated on a confirmed opening: vision-only
        # motion past the hold window still falls to UNKNOWN.
        self.confirm_closed()
        self.feed(pct=50)  # motion entry -> OPENING, unconfirmed
        for _ in range(4):
            state = self.feed(valid=False, pct=None)
        assert state.state == "UNKNOWN"

    def test_slow_commanded_opening_start_does_not_stall(self):
        # 21:19 incident: a slow opener start keeps the marker inside the
        # closed deadband for ~1.5s; counting those flat frames entered
        # STALLED (which publishes open and clears the command window) and
        # the next deadband frames then confirmed CLOSED on a moving door.
        self.confirm_closed()
        self.feed(command=Command("open", "opening", self.now), pct=0)
        for _ in range(6):
            state = self.feed(pct=0)  # motor startup, still in deadband
        assert state.state == "OPENING"
        assert state.ha_state == "opening"
