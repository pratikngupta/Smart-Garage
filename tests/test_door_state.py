# tests/test_door_state.py
from unittest import TestCase

from backend.vision.door_state import DoorStateConfig, DoorStateMachine, Observation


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
