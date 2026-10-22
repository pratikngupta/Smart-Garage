"""Simple Scrypted motion feed handling.

Subscribes to Scrypted motion topics (configurable via
SCRYPTED_MOTION_TOPIC_PATTERN, default: /{camera_id}/motionDetected) that
publish "true" or "false". True switches the tracker to fast polling mode;
false switches it back to normal mode (once every camera reports false).
"""
import time

from .config import SCRYPTED_MOTION_TOPICS

# Payloads we treat as "motion = true" (payloads are upper-cased first).
TRUTHY_PAYLOADS = ("TRUE", "1", "ON", "YES")


def is_motion_topic(topic: str) -> bool:
    return topic in SCRYPTED_MOTION_TOPICS


def device_id_for_topic(topic: str):
    """Extract the camera device id from '/{camera_id}/motionDetected'."""
    parts = topic.split("/")
    if len(parts) > 1 and parts[1].isdigit():
        return int(parts[1])
    return None


def parse_motion(payload: str) -> bool:
    return payload.strip().upper() in TRUTHY_PAYLOADS


class MotionTracker:
    """Tracks per-camera motion flags; 'any active camera' means motion."""

    def __init__(self, device_ids):
        self.devices = {did: False for did in device_ids}
        self.last_device = None
        self.last_time = 0.0

    def update(self, device_id, active: bool) -> int:
        """Set one camera's flag. Returns the number of active cameras."""
        if device_id is not None:
            self.devices[device_id] = active
            self.last_time = time.time()
            if active:
                self.last_device = device_id
        return self.active_count

    @property
    def active_count(self) -> int:
        return sum(1 for v in self.devices.values() if v)

    @property
    def any_active(self) -> bool:
        return self.active_count > 0
