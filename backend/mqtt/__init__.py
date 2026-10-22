"""Home Assistant MQTT bridge package for the garage camera door tracker."""
from .config import (
    DEFAULT_MQTT_BROKER,
    DEFAULT_MQTT_CLIENT_ID,
    DEFAULT_MQTT_PASSWORD,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_USER,
    SCRYPTED_MOTION_DEVICE_IDS,
    SCRYPTED_MOTION_TOPIC_PATTERN,
    SCRYPTED_MOTION_TOPICS,
)

__all__ = [
    "HomeAssistantMQTTBridge",
    "MotionTracker",
    "DEFAULT_MQTT_BROKER",
    "DEFAULT_MQTT_CLIENT_ID",
    "DEFAULT_MQTT_PASSWORD",
    "DEFAULT_MQTT_PORT",
    "DEFAULT_MQTT_USER",
    "SCRYPTED_MOTION_DEVICE_IDS",
    "SCRYPTED_MOTION_TOPIC_PATTERN",
    "SCRYPTED_MOTION_TOPICS",
]


def __getattr__(name: str):
    if name == "HomeAssistantMQTTBridge":
        from .bridge import HomeAssistantMQTTBridge

        return HomeAssistantMQTTBridge
    if name == "MotionTracker":
        from .motion import MotionTracker

        return MotionTracker
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
