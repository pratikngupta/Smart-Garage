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

    def test_mid_travel_frame_does_not_confirm(self):
        self.feed(pct=0)
        self.feed(pct=0)
        state = self.feed(pct=50)
        assert state.state == "UNKNOWN"

        # The mid-travel frame reset the closed-frame counter: two more
        # closed frames are not enough to confirm.
        self.feed(pct=0)
        state = self.feed(pct=0)
        assert state.state == "UNKNOWN"

    def test_invalid_frame_breaks_confirmation(self):
        self.feed(pct=0)
        self.feed(pct=0)
        self.feed(valid=False, pct=None)
        state = self.feed(pct=0)
        assert state.state != "CLOSED"
        assert state.confirmed is False
