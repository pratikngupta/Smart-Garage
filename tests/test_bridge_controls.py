# tests/test_bridge_controls.py
from unittest import TestCase, mock

from backend.mqtt import bridge as bridge_module
from backend.mqtt.bridge import HomeAssistantMQTTBridge
from backend.mqtt.config import (
    AVAILABILITY_TOPIC,
    CALIBRATE_CLOSED_TOPIC,
    CALIBRATE_OPEN_TOPIC,
    COMMAND_TOPIC,
    SCAN_TOPIC,
    SCRYPTED_MOTION_TOPICS,
    STATUS_DISABLED_SET_TOPIC,
    STATUS_DISABLED_STATE_TOPIC,
    TRIGGER_TOPIC,
)
from backend.state import GLOBAL_STATE
from backend.vision.door_state import DoorState


class FakeMQTTClient:
    """Minimal stand-in for paho's client: records subscribes and publishes."""

    def __init__(self):
        self.subscribed = []
        self.published = []

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload))


class FakeMessage:
    def __init__(self, topic, payload):
        self.topic = topic
        self.payload = payload.encode()


def _detection(valid: bool, open_percent):
    """A detect_garage_status result carrying only the keys the bridge reads."""
    return {
        "valid": valid,
        "open_percent": open_percent,
        "confidence": 0.9,
        "inference_ms": 12.0,
        "tag_detected": valid,
        "status": "PARTIALLY OPEN" if valid else "UNKNOWN",
        "y_pos": 500 if valid else None,
    }


def _open_door_state(position_pct: int = 42) -> DoorState:
    """A DoorState the machine would return for one valid mid-travel frame."""
    return DoorState(
        state="OPEN",
        ha_state="open",
        position_pct=position_pct,
        motion="still",
    )


class HAControlsStillWorkTests(TestCase):
    """The dashboard being off must not remove any Home Assistant control path."""

    def _bridge(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_command_topics_are_subscribed_with_dashboard_off(self):
        bridge = self._bridge()
        bridge._on_connect(bridge.client, None, None, 0)
        for topic in (
            COMMAND_TOPIC,
            TRIGGER_TOPIC,
            SCAN_TOPIC,
            CALIBRATE_CLOSED_TOPIC,
            CALIBRATE_OPEN_TOPIC,
            STATUS_DISABLED_SET_TOPIC,
        ):
            assert topic in bridge.client.subscribed, f"{topic} not subscribed"
        for topic in SCRYPTED_MOTION_TOPICS:
            assert topic in bridge.client.subscribed, f"motion topic {topic} not subscribed"

    def test_scan_command_wakes_the_loop_with_dashboard_off(self):
        bridge = self._bridge()
        bridge.wake_event.clear()
        bridge._on_message(bridge.client, None, FakeMessage(SCAN_TOPIC, "scan"))
        assert bridge.wake_event.is_set()

    def test_availability_and_disable_state_published_on_connect_with_dashboard_off(self):
        bridge = self._bridge()
        bridge._on_connect(bridge.client, None, None, 0)
        published = dict(bridge.client.published)
        assert published[AVAILABILITY_TOPIC] == "online"
        assert published[STATUS_DISABLED_STATE_TOPIC] in ("ON", "OFF")


class BridgeDoorStateIntegrationTests(TestCase):
    """The bridge feeds the door state machine; it no longer smooths on its own."""

    def _bridge(self):
        bridge = HomeAssistantMQTTBridge(enable_web=False)
        bridge.client = FakeMQTTClient()
        return bridge

    def test_no_detection_smoother_attribute(self):
        bridge = self._bridge()
        assert not hasattr(bridge, "_smoother"), "DetectionSmoother is gone from the bridge"

    def test_bridge_uses_monotonic_clock(self):
        """The machine's clock is time.monotonic(), never the wall clock."""
        bridge = self._bridge()
        with mock.patch.object(
            bridge._state_machine, "update", return_value=_open_door_state()
        ) as update, mock.patch("time.monotonic", return_value=1234.5):
            bridge._track_frame(_detection(valid=True, open_percent=42))
        assert update.call_count == 1
        assert update.call_args.args[0].now == 1234.5

    def test_invalid_detection_stays_invalid_despite_a_held_median(self):
        """valid comes from the detector, not from the estimator returning a number.

        PositionEstimator holds its window median indefinitely, so the position
        below is stale -- but valid=False is what routes the frame into
        DoorStateMachine._handle_miss instead of being trusted as a fresh read.
        """
        bridge = self._bridge()
        with mock.patch.object(
            bridge._state_machine, "update", return_value=_open_door_state()
        ) as update:
            bridge._estimator.push(40)
            bridge._track_frame(_detection(valid=False, open_percent=None))
        observation = update.call_args.args[0]
        assert observation.valid is False
        assert observation.position_pct == 40

    def test_resolution_change_resets_position_history(self):
        """A new calibration clears the window so old readings are not medianed in."""
        bridge = self._bridge()
        assert bridge._estimator.push(50) == 50
        recalibrated = dict(bridge._calibration, reference_resolution=[1280, 720])
        with mock.patch.object(
            bridge_module, "load_calibration", return_value=recalibrated
        ):
            bridge._track_frame(_detection(valid=True, open_percent=None))
        # Window cleared: the stale 50 must not survive into the next median.
        assert bridge._estimator.push(None) is None

    def test_status_disabled_still_overrides(self):
        """The disabled override applies after the state machine, not before."""
        bridge = self._bridge()
        door_state = DoorState(
            state="OPEN", ha_state="open", position_pct=100, motion="still"
        )
        GLOBAL_STATE.status_disabled = True
        try:
            ha_state, pct, motion = bridge._resolve_publish(door_state)
        finally:
            GLOBAL_STATE.status_disabled = False
        assert ha_state == "closed"
        assert pct == 0
        assert motion == "disabled"
