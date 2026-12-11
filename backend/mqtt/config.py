"""Configuration defaults and MQTT topic constants for the HA bridge."""
import os

TruthyEnvValues = {"1", "true", "yes", "on"}


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean environment variable. Unset or empty means `default`.

    Accepted truthy values (case-insensitive, whitespace ignored): 1, true, yes, on.
    Any other value is treated as false.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in TruthyEnvValues


# MQTT & Web Configuration Defaults
DEFAULT_MQTT_BROKER = os.environ.get("MQTT_BROKER", "localhost")
DEFAULT_MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
DEFAULT_MQTT_CLIENT_ID = os.environ.get("MQTT_CLIENT_ID", "garage")
DEFAULT_MQTT_USER = os.environ.get("MQTT_USER", "")
DEFAULT_MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
DEFAULT_DISCOVERY_PREFIX = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")
DEFAULT_WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))
DEFAULT_WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
# The dashboard is opt-in: Home Assistant/MQTT is the primary control surface.
DEFAULT_WEB_ENABLED = env_flag("WEB_DASHBOARD_ENABLED", False)

# Optional Home Assistant REST API integration for button trigger
DEFAULT_HA_URL = os.environ.get("HA_URL", "")  # e.g. "http://10.0.0.100:8123"
DEFAULT_HA_TOKEN = os.environ.get("HA_TOKEN", "")  # Long-Lived Access Token
DEFAULT_TRIGGER_BUTTON = os.environ.get(
    "HA_TRIGGER_BUTTON", "button.garage_smart_garage_garage_door_trigger"
)

# Topic Base
BASE_TOPIC = "garage_camera"
AVAILABILITY_TOPIC = f"{BASE_TOPIC}/status"
# The cover's availability is scoped to the door: it goes offline whenever the
# state machine has no ha_state, which is not a condition for the bridge as a whole.
DOOR_AVAILABILITY_TOPIC = f"{BASE_TOPIC}/door/availability"
# JSON attributes for the diagnostics sensor, kept separate from ATTRIBUTES_TOPIC
# because that topic is already the cover's json_attributes_topic.
DIAGNOSTICS_TOPIC = f"{BASE_TOPIC}/door/diagnostics"
STATE_TOPIC = f"{BASE_TOPIC}/door/state"
POSITION_TOPIC = f"{BASE_TOPIC}/door/position"
COMMAND_TOPIC = f"{BASE_TOPIC}/door/set"
TRIGGER_TOPIC = f"{BASE_TOPIC}/trigger"
SCAN_TOPIC = f"{BASE_TOPIC}/scan"
CALIBRATE_CLOSED_TOPIC = f"{BASE_TOPIC}/calibrate/closed"
CALIBRATE_OPEN_TOPIC = f"{BASE_TOPIC}/calibrate/open"
CALIBRATE_RESULT_TOPIC = f"{BASE_TOPIC}/calibrate/result"
STATUS_DISABLED_SET_TOPIC = f"{BASE_TOPIC}/status_disabled/set"
STATUS_DISABLED_STATE_TOPIC = f"{BASE_TOPIC}/status_disabled/state"
POLL_INTERVAL_TOPIC = f"{BASE_TOPIC}/door/poll_interval"
ATTRIBUTES_TOPIC = f"{BASE_TOPIC}/door/attributes"
CONFIDENCE_TOPIC = f"{BASE_TOPIC}/door/confidence"
INFERENCE_TOPIC = f"{BASE_TOPIC}/door/inference_ms"
IMAGE_TOPIC = f"{BASE_TOPIC}/annotated/image"
MOTION_TOPIC = f"{BASE_TOPIC}/motion/detected"

# Scrypted MQTT motion topic pattern
# Default: raw per-camera topic /{did}/motionDetected (publishes "true"/"false")
# Override for Scrypted property topic: scrypted/device/{did}/property/motionDetected
SCRYPTED_MOTION_TOPIC_PATTERN = os.environ.get(
    "SCRYPTED_MOTION_TOPIC_PATTERN", "/{did}/motionDetected"
)
_RAW_DEVICE_IDS = os.environ.get("SCRYPTED_MOTION_DEVICE_IDS", "34")
SCRYPTED_MOTION_DEVICE_IDS = [
    int(x.strip()) for x in _RAW_DEVICE_IDS.split(",") if x.strip()
]
SCRYPTED_MOTION_TOPICS = [
    SCRYPTED_MOTION_TOPIC_PATTERN.format(did=did)
    for did in SCRYPTED_MOTION_DEVICE_IDS
]

# Polling intervals
IDLE_INTERVAL = float(os.environ.get("POLL_INTERVAL_IDLE", "3.0"))  # Seconds when stationary
MOVING_INTERVAL = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))  # Seconds when moving
TRIGGER_FAST_POLL_DURATION = float(os.environ.get("TRIGGER_FAST_POLL_DURATION", "30.0"))  # Fast mode duration after button trigger or motion


def is_fast_mode(now: float, fast_polling_until: float, motion: str, polling_mode: str) -> bool:
    """Determines whether the tracker should poll at fast (moving) interval."""
    if polling_mode == "moving":
        return True
    return (now < fast_polling_until) or (motion != "stationary")
