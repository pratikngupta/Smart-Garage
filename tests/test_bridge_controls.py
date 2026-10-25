# tests/test_bridge_controls.py
from unittest import TestCase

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
