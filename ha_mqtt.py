#!/usr/bin/env python3
"""
Home Assistant MQTT Integration for Garage Camera Door Tracker

Publishes auto-discovery topics and live status to Home Assistant:
- cover.garage_camera_vision (device_class: garage, position 0-100%, states: closed/open/opening/closing)
- sensor.garage_camera_door_position (0% to 100%)
- sensor.garage_camera_detection_confidence
- camera.garage_camera_annotated (live visual image with overlay)

Optionally handles OPEN / CLOSE / STOP commands by triggering the garage door
button in Home Assistant via REST API or MQTT.
"""

import argparse
import json
import os
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

# Ensure standard output and error are flushed immediately to Docker logs
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(line_buffering=True)

import cv2
import numpy as np
import paho.mqtt.client as mqtt
import requests

from detector import (
    _ARUCO_DETECTOR,
    ARUCO_TARGET_ID,
    detect_garage_status,
    DetectionSmoother,
    load_calibration,
    save_calibration,
)

from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot
from web_dashboard import GLOBAL_STATE, start_web_server

# MQTT & Web Configuration Defaults
DEFAULT_MQTT_BROKER = os.environ.get("MQTT_BROKER", "localhost")
DEFAULT_MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
DEFAULT_MQTT_USER = os.environ.get("MQTT_USER", "")
DEFAULT_MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
DEFAULT_DISCOVERY_PREFIX = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")
DEFAULT_WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))

# Optional Home Assistant REST API integration for button trigger
DEFAULT_HA_URL = os.environ.get("HA_URL", "")  # e.g. "http://10.0.0.100:8123"
DEFAULT_HA_TOKEN = os.environ.get("HA_TOKEN", "")  # Long-Lived Access Token
DEFAULT_TRIGGER_BUTTON = os.environ.get(
    "HA_TRIGGER_BUTTON", "button.garage_smart_garage_garage_door_trigger"
)

# Topic Base
BASE_TOPIC = "garage_camera"
AVAILABILITY_TOPIC = f"{BASE_TOPIC}/status"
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

# Scrypted MQTT plugin topic for motion detection
# Scrypted's MQTT plugin publishes device property changes to:
#   scrypted/device/{deviceId}/property/{propertyName}
# Supports multiple camera device IDs for multi-camera setups.
_RAW_DEVICE_IDS = os.environ.get("SCRYPTED_MOTION_DEVICE_IDS", "34")
SCRYPTED_MOTION_DEVICE_IDS = [
    int(x.strip()) for x in _RAW_DEVICE_IDS.split(",") if x.strip()
]
SCRYPTED_MOTION_TOPICS = [
    f"/{did}/motionDetected" for did in SCRYPTED_MOTION_DEVICE_IDS
]
# Polling intervals
IDLE_INTERVAL = float(os.environ.get("POLL_INTERVAL_IDLE", "3.0"))  # Seconds when stationary
MOVING_INTERVAL = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))  # Seconds when moving
TRIGGER_FAST_POLL_DURATION = float(os.environ.get("TRIGGER_FAST_POLL_DURATION", "30.0"))  # Fast mode duration after button trigger or motion


class HomeAssistantMQTTBridge:
    def __init__(
        self,
        broker: str = DEFAULT_MQTT_BROKER,
        port: int = DEFAULT_MQTT_PORT,
        username: str = DEFAULT_MQTT_USER,
        password: str = DEFAULT_MQTT_PASSWORD,
        webhook_url: str = DEFAULT_WEBHOOK_URL,
        discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX,
        publish_camera: bool = True,
        ha_url: str = DEFAULT_HA_URL,
        ha_token: str = DEFAULT_HA_TOKEN,
        trigger_button: str = DEFAULT_TRIGGER_BUTTON,
        web_port: int = DEFAULT_WEB_PORT,
        enable_web: bool = True,
    ):
        self.broker = broker
        self.port = port
        self.username = username
        self.password = password
        self.webhook_url = webhook_url
        self.discovery_prefix = discovery_prefix
        self.publish_camera = publish_camera
        self.ha_url = ha_url.rstrip("/") if ha_url else ""
        self.ha_token = ha_token
        self.trigger_button = trigger_button
        self.web_port = web_port
        self.enable_web = enable_web
        self.web_server = None

        self.fast_polling_until = 0.0
        self.wake_event = threading.Event()
        self._smoother = DetectionSmoother(miss_threshold=4)

        # Set configured polling frequencies on GLOBAL_STATE for web dashboard
        GLOBAL_STATE.poll_interval_idle = IDLE_INTERVAL
        GLOBAL_STATE.poll_interval_moving = MOVING_INTERVAL
        GLOBAL_STATE.current_poll_interval = IDLE_INTERVAL
        GLOBAL_STATE.polling_mode = "idle"

        # Connect web dashboard trigger button to fast polling
        GLOBAL_STATE.register_trigger_callback(self.trigger_fast_polling)
        GLOBAL_STATE.ha_configured = bool(self.ha_url and self.ha_token)

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="garage_vision_tracker",
        )
        if self.username:
            self.client.username_pw_set(self.username, self.password)

        # Set callbacks
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        # Set LWT so HA marks entity offline if service terminates
        self.client.will_set(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)

        self.running = False
        self.last_pct: Optional[int] = None
        self.current_state = "closed"
        self.current_pct = 0
        self.stationary_count = 10
        self.commanded_state: Optional[str] = None
        self.commanded_until = 0.0

        # Per-device motion tracking from Scrypted cameras
        self._motion_devices: Dict[int, bool] = {did: False for did in SCRYPTED_MOTION_DEVICE_IDS}
        self._last_motion_device: Optional[int] = None
        self._last_motion_time = 0.0

    def trigger_fast_polling(self, duration: float = TRIGGER_FAST_POLL_DURATION, source: str = "button"):
        """Switches immediately to POLL_INTERVAL_MOVING mode for duration seconds and wakes up loop.
        
        Args:
            duration: How long to stay in fast polling mode.
            source: 'button' (HA button press) or 'motion' (Scrypted motion webhook).
        """
        self.fast_polling_until = max(self.fast_polling_until, time.time() + duration)
        self.stationary_count = 0
        
        if source == "motion":
            # Motion detected via Scrypted camera — publish to MQTT for HA automations
            print(f"[+] Motion detected via camera! Switching to MOVING polling mode ({MOVING_INTERVAL}s) for {duration:.0f}s.", flush=True)
            self.client.publish(MOTION_TOPIC, payload="detected", qos=1, retain=True)
        else:
            print(f"[*] Button triggered! Switched to MOVING polling mode ({MOVING_INTERVAL}s) for {duration:.0f}s.", flush=True)
        
        self.wake_event.set()

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        print(f"Connected to MQTT broker (rc: {rc})")
        # Subscribe to command, trigger, scan, calibrate, and status topics from HA
        client.subscribe(COMMAND_TOPIC, qos=1)
        client.subscribe(TRIGGER_TOPIC, qos=1)
        client.subscribe(f"{BASE_TOPIC}/door/trigger", qos=1)
        client.subscribe(SCAN_TOPIC, qos=1)
        client.subscribe(CALIBRATE_CLOSED_TOPIC, qos=1)
        client.subscribe(CALIBRATE_OPEN_TOPIC, qos=1)
        client.subscribe(STATUS_DISABLED_SET_TOPIC, qos=1)

        # Subscribe to Scrypted motion topics for all configured camera devices
        for _topic in SCRYPTED_MOTION_TOPICS:
            client.subscribe(_topic, qos=1)
            _did = _topic.split("/")[1]  # Extract device ID from topic (e.g. "/34/motionDetected")
            print(f"[+] Subscribed to Scrypted motion topic: {_topic} (device {_did})", flush=True)

        client.publish(AVAILABILITY_TOPIC, payload="online", qos=1, retain=True)
        client.publish(
            STATUS_DISABLED_STATE_TOPIC,
            payload="ON" if GLOBAL_STATE.status_disabled else "OFF",
            qos=1,
            retain=True,
        )
        client.publish(POLL_INTERVAL_TOPIC, payload=f"{IDLE_INTERVAL:.1f}", qos=0, retain=True)
        client.publish(MOTION_TOPIC, payload="clear", qos=1, retain=True)
        self.publish_discovery()

    def _on_message(self, client, userdata, msg):
        """Handles incoming command & trigger payloads from Home Assistant."""
        try:
            topic = msg.topic
            payload = msg.payload.decode("utf-8").strip().upper()
            print(f"Received MQTT command on '{topic}': '{payload}' (current door state: {self.current_state}, {self.current_pct}%)", flush=True)

            # Scrypted motion detection: payload is "true" or "false"
            if topic in SCRYPTED_MOTION_TOPICS:
                # Extract device ID from the topic (e.g. "/34/motionDetected" -> parts ['', '34', 'motionDetected'])
                _topic_parts = topic.split("/")
                device_id = int(_topic_parts[1]) if len(_topic_parts) > 1 else None
                is_motion = payload in ["TRUE", "1", "ON", "YES"]

                if device_id is not None:
                    self._motion_devices[device_id] = is_motion
                    self._last_motion_time = time.time()

                # Count how many devices report motion
                active_count = sum(1 for v in self._motion_devices.values() if v)
                any_motion = active_count > 0

                if is_motion:
                    if device_id is not None:
                        self._last_motion_device = device_id
                    print(f"[+] Motion detected via Scrypted device {device_id or '?'} ({active_count} active camera(s)). Switching to fast polling...", flush=True)
                    self.client.publish(MOTION_TOPIC, payload="detected", qos=1, retain=True)
                    # Publish per-device state
                    if device_id is not None:
                        self.client.publish(
                            f"{BASE_TOPIC}/motion/device/{device_id}",
                            payload="detected",
                            qos=1,
                            retain=True,
                        )
                    self.trigger_fast_polling(source="motion")
                else:
                    print(f"[+] Motion cleared via Scrypted device {device_id or '?'} ({active_count} active camera(s)).", flush=True)
                    self.client.publish(MOTION_TOPIC, payload="clear", qos=1, retain=True)
                    # Publish per-device state
                    if device_id is not None:
                        self.client.publish(
                            f"{BASE_TOPIC}/motion/device/{device_id}",
                            payload="clear",
                            qos=1,
                            retain=True,
                        )
                    # Only clear motion if NO cameras report it
                    if not any_motion:
                        if self.enable_web and GLOBAL_STATE.motion == "motion_detected":
                            GLOBAL_STATE.motion = "stationary"
                            GLOBAL_STATE.broadcast_ws()
                return

            if topic == SCAN_TOPIC:
                print("[*] Scan on demand triggered via MQTT. Waking loop...", flush=True)
                self.wake_event.set()
                return

            if topic == CALIBRATE_CLOSED_TOPIC:
                print("[*] Calibrate CLOSED triggered via MQTT.", flush=True)
                self.handle_calibrate_closed()
                return

            if topic == CALIBRATE_OPEN_TOPIC:
                print("[*] Calibrate OPEN triggered via MQTT.", flush=True)
                self.handle_calibrate_open()
                return

            if topic == STATUS_DISABLED_SET_TOPIC:
                disabled = payload in ["ON", "TRUE", "1", "DISABLE", "DISABLED"]
                print(f"[*] Status disabled = {disabled} requested via MQTT.", flush=True)
                self.handle_status_disabled(disabled)
                return

            # When the garage door button is pressed, immediately switch to POLL_INTERVAL_MOVING mode!
            self.trigger_fast_polling()

            # Set commanded state immediately so Home Assistant UI does not snap back during motor startup delay
            if payload in ["OPEN", "OPENING"]:
                self.commanded_state = "opening"
                self.commanded_until = time.time() + 5.0
                self.current_state = "opening"
                self.stationary_count = 0
                self.client.publish(STATE_TOPIC, payload="opening", qos=0, retain=True)
                if self.enable_web:
                    GLOBAL_STATE.motion = "opening"
                    GLOBAL_STATE.status = "OPENING"
                    GLOBAL_STATE.broadcast_ws()
            elif payload in ["CLOSE", "CLOSING"]:
                self.commanded_state = "closing"
                self.commanded_until = time.time() + 5.0
                self.current_state = "closing"
                self.stationary_count = 0
                self.client.publish(STATE_TOPIC, payload="closing", qos=0, retain=True)
                if self.enable_web:
                    GLOBAL_STATE.motion = "closing"
                    GLOBAL_STATE.status = "CLOSING"
                    GLOBAL_STATE.broadcast_ws()
            elif payload == "STOP":
                self.commanded_state = None
                self.commanded_until = 0.0
                self.stationary_count = 4
                self.current_state = "open" if self.current_pct > 3 else "closed"

            if topic == COMMAND_TOPIC:
                if payload == "OPEN":
                    if self.current_pct < 90:
                        self.trigger_garage_button()
                    else:
                        print("Door is already open/opening; ignoring OPEN command.", flush=True)
                elif payload == "CLOSE":
                    if self.current_pct > 10:
                        self.trigger_garage_button()
                    else:
                        print("Door is already closed/closing; ignoring CLOSE command.", flush=True)
                elif payload == "STOP":
                    if self.current_state in ["opening", "closing"]:
                        self.trigger_garage_button()
            elif "trigger" in topic:
                print(f"[*] Button trigger notification received on {topic}. Fast tracking active.", flush=True)
        except Exception as e:
            print(f"Error processing command {msg.payload}: {e}", file=sys.stderr)

    def handle_calibrate_closed(self):
        """Captures frame, detects ArUco marker, updates closed baseline and corridor."""
        try:
            img_path = take_snapshot(
                base_url=self.webhook_url,
                output_dir="snapshots",
                custom_filename="ha_live.jpg",
                timeout=5,
            )
            img = cv2.imread(str(img_path))
            if img is None or _ARUCO_DETECTOR is None:
                err_msg = "Camera snapshot read error during calibration"
                print(f"[!] {err_msg}", file=sys.stderr)
                self.client.publish(
                    CALIBRATE_RESULT_TOPIC,
                    json.dumps({"success": False, "error": err_msg, "action": "calibrate_closed"}),
                    qos=1,
                )
                return

            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)
            if ids is None or len(ids) == 0:
                err_msg = "No ArUco marker ID 0 found in frame for closed calibration"
                print(f"[!] {err_msg}", file=sys.stderr)
                self.client.publish(
                    CALIBRATE_RESULT_TOPIC,
                    json.dumps({"success": False, "error": err_msg, "action": "calibrate_closed"}),
                    qos=1,
                )
                return

            h_img, w_img = img.shape[:2]
            c = corners[0][0]
            cx = int(round(float(np.mean(c[:, 0]))))
            cy = int(round(float(np.mean(c[:, 1]))))
            tag_w = int(round(float(np.max(c[:, 0]) - np.min(c[:, 0]))))

            margin_px = max(250, int(tag_w * 4.0))
            x_min = max(0.05, round((cx - margin_px) / float(w_img), 3))
            x_max = min(0.95, round((cx + margin_px) / float(w_img), 3))
            y_max = min(0.98, round((cy + int(tag_w * 1.5)) / float(h_img), 3))

            updates = {
                "reference_resolution": [w_img, h_img],
                "y_closed": cy,
                "corridor_x_min_ratio": x_min,
                "corridor_x_max_ratio": x_max,
                "corridor_y_max_ratio": y_max,
                "door_frame_left": max(50, cx - int(tag_w * 8.0)),
                "door_frame_right": min(w_img - 50, cx + int(tag_w * 8.0)),
                "door_frame_floor": min(h_img - 20, cy + int(tag_w * 1.5)),
            }
            new_calib = save_calibration(updates)
            self._smoother.reset()
            print(f"[✓] Calibrated CLOSED baseline at Y={cy}px (corridor X: {x_min}-{x_max})", flush=True)

            self.client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": True, "action": "calibrate_closed", "y_closed": cy, "corridor_x": [x_min, x_max]}),
                qos=1,
            )
            self.wake_event.set()
        except Exception as err:
            print(f"[!] Error during closed calibration: {err}", file=sys.stderr)
            self.client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": False, "error": str(err), "action": "calibrate_closed"}),
                qos=1,
            )

    def handle_calibrate_open(self):
        """Captures frame, detects ArUco marker or calculates ceiling limit, updates open baseline."""
        try:
            img_path = take_snapshot(
                base_url=self.webhook_url,
                output_dir="snapshots",
                custom_filename="ha_live.jpg",
                timeout=5,
            )
            img = cv2.imread(str(img_path))
            calib = load_calibration()
            y_closed = calib.get("y_closed", 796)

            y_open = max(180, int(y_closed - 550))
            if img is not None and _ARUCO_DETECTOR is not None:
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)
                if ids is not None and len(ids) > 0:
                    c = corners[0][0]
                    y_open = int(round(float(np.mean(c[:, 1]))))

            updates = {
                "y_open": y_open,
                "corridor_y_min_ratio": max(0.05, round(y_open / 1296.0 - 0.05, 3)),
                "door_frame_header": y_open,
            }
            new_calib = save_calibration(updates)
            self._smoother.reset()
            print(f"[✓] Calibrated OPEN limit at Y={y_open}px (travel: {y_closed - y_open}px)", flush=True)

            self.client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": True, "action": "calibrate_open", "y_open": y_open}),
                qos=1,
            )
            self.wake_event.set()
        except Exception as err:
            print(f"[!] Error during open calibration: {err}", file=sys.stderr)
            self.client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": False, "error": str(err), "action": "calibrate_open"}),
                qos=1,
            )

    def handle_status_disabled(self, disabled: bool):
        """Sets status_disabled state, saves to calibration.json, and publishes MQTT state."""
        try:
            GLOBAL_STATE.set_status_disabled(disabled)
            save_calibration({"status_disabled": disabled})
            state_str = "ON" if disabled else "OFF"
            self.client.publish(STATUS_DISABLED_STATE_TOPIC, payload=state_str, qos=1, retain=True)
            print(f"[✓] Door status tracking disabled = {disabled} ({state_str})", flush=True)
            self.wake_event.set()
        except Exception as err:
            print(f"[!] Error setting status_disabled: {err}", file=sys.stderr)

    def trigger_garage_button(self):
        """Triggers the garage door button in Home Assistant if configured."""
        if not self.ha_url or not self.ha_token:
            print("HA_URL and HA_TOKEN not configured; relying on HA Template Cover or Automation to trigger button.")
            return

        api_url = f"{self.ha_url}/api/services/button/press"
        headers = {
            "Authorization": f"Bearer {self.ha_token}",
            "Content-Type": "application/json",
        }
        data = {"entity_id": self.trigger_button}

        try:
            print(f"Pressing button {self.trigger_button} via Home Assistant API...")
            resp = requests.post(api_url, headers=headers, json=data, timeout=5)
            if resp.status_code == 200:
                print("Button pressed successfully.")
            else:
                print(f"HA API responded with HTTP {resp.status_code}: {resp.text}", file=sys.stderr)
        except Exception as err:
            print(f"Failed to call HA button press API: {err}", file=sys.stderr)

    def connect(self, max_retries: int = 30, retry_delay: float = 2.0):
        print(f"Connecting to MQTT broker at {self.broker}:{self.port}...", flush=True)
        for attempt in range(1, max_retries + 1):
            try:
                self.client.connect(self.broker, self.port, keepalive=60)
                self.client.loop_start()
                print("MQTT connection initiated.", flush=True)
                return
            except (ConnectionRefusedError, OSError) as err:
                print(
                    f"[{attempt}/{max_retries}] MQTT broker ({self.broker}:{self.port}) not ready yet: {err}. Retrying in {retry_delay}s...",
                    flush=True,
                )
                time.sleep(retry_delay)
        raise RuntimeError(f"Could not connect to MQTT broker at {self.broker}:{self.port} after {max_retries} attempts.")

    def publish_discovery(self):
        """Publishes Home Assistant MQTT Discovery payloads for Cover, Sensor & Camera."""
        device_info = {
            "identifiers": ["garage_camera_door_tracker"],
            "name": "Garage Door Camera Vision",
            "model": "Vision AI Door Tracker",
            "manufacturer": "Scrypted Vision",
            "sw_version": "1.0.0",
        }

        # 1. Cover Entity -> cover.garage_camera_vision
        cover_config = {
            "name": "Garage Camera Vision",
            "unique_id": "garage_camera_vision_door",
            "object_id": "garage_camera_vision",
            "device_class": "garage",
            "state_topic": STATE_TOPIC,
            "position_topic": POSITION_TOPIC,
            "command_topic": COMMAND_TOPIC,
            "payload_open": "OPEN",
            "payload_close": "CLOSE",
            "payload_stop": "STOP",
            "json_attributes_topic": ATTRIBUTES_TOPIC,
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_available": "online",
            "payload_not_available": "offline",
            "state_open": "open",
            "state_opening": "opening",
            "state_closed": "closed",
            "state_closing": "closing",
            "position_open": 100,
            "position_closed": 0,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/cover/garage_camera/vision/config",
            json.dumps(cover_config),
            qos=1,
            retain=True,
        )

        # 2. Position Sensor -> sensor.garage_camera_door_position
        pos_sensor_config = {
            "name": "Garage Camera Door Position",
            "unique_id": "garage_camera_door_position",
            "object_id": "garage_camera_door_position",
            "state_topic": POSITION_TOPIC,
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:garage-open-variant",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/sensor/garage_camera/position/config",
            json.dumps(pos_sensor_config),
            qos=1,
            retain=True,
        )

        # 3. Confidence Sensor -> sensor.garage_camera_confidence
        sensor_config = {
            "name": "Garage Camera Detection Confidence",
            "unique_id": "garage_camera_door_confidence",
            "object_id": "garage_camera_confidence",
            "state_topic": CONFIDENCE_TOPIC,
            "unit_of_measurement": "%",
            "state_class": "measurement",
            "icon": "mdi:percent",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/sensor/garage_camera/confidence/config",
            json.dumps(sensor_config),
            qos=1,
            retain=True,
        )

        # 4. Inference Time Sensor -> sensor.garage_camera_inference_time
        inf_sensor_config = {
            "name": "Garage Camera Inference Time",
            "unique_id": "garage_camera_door_inference_time",
            "object_id": "garage_camera_inference_time",
            "state_topic": INFERENCE_TOPIC,
            "unit_of_measurement": "ms",
            "state_class": "measurement",
            "entity_category": "diagnostic",
            "icon": "mdi:timer-outline",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/sensor/garage_camera/inference_time/config",
            json.dumps(inf_sensor_config),
            qos=1,
            retain=True,
        )

        # 5. Camera Entity (Annotated Feed)
        if self.publish_camera:
            camera_config = {
                "name": "Garage Door Status Camera",
                "unique_id": "garage_camera_annotated_feed",
                "topic": IMAGE_TOPIC,
                "availability_topic": AVAILABILITY_TOPIC,
                "device": device_info,
            }
            self.client.publish(
                f"{self.discovery_prefix}/camera/garage_camera/annotated/config",
                json.dumps(camera_config),
                qos=1,
                retain=True,
            )

        # 6. Button Entity -> button.garage_camera_scan_now
        scan_button_config = {
            "name": "Garage Camera Scan Now",
            "unique_id": "garage_camera_scan_now_button",
            "object_id": "garage_camera_scan_now",
            "command_topic": SCAN_TOPIC,
            "payload_press": "SCAN",
            "icon": "mdi:camera-retake-outline",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/button/garage_camera/scan/config",
            json.dumps(scan_button_config),
            qos=1,
            retain=True,
        )

        # 7. Button Entity -> button.garage_camera_calibrate_closed
        cal_closed_config = {
            "name": "Garage Camera Calibrate Closed",
            "unique_id": "garage_camera_calibrate_closed_button",
            "object_id": "garage_camera_calibrate_closed",
            "command_topic": CALIBRATE_CLOSED_TOPIC,
            "payload_press": "CALIBRATE",
            "icon": "mdi:camera-metering-spot",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/button/garage_camera/calibrate_closed/config",
            json.dumps(cal_closed_config),
            qos=1,
            retain=True,
        )

        # 8. Button Entity -> button.garage_camera_calibrate_open
        cal_open_config = {
            "name": "Garage Camera Calibrate Open",
            "unique_id": "garage_camera_calibrate_open_button",
            "object_id": "garage_camera_calibrate_open",
            "command_topic": CALIBRATE_OPEN_TOPIC,
            "payload_press": "CALIBRATE",
            "icon": "mdi:arrow-up-bold-box-outline",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/button/garage_camera/calibrate_open/config",
            json.dumps(cal_open_config),
            qos=1,
            retain=True,
        )

        # 9. Switch Entity -> switch.garage_camera_disable_status
        disable_switch_config = {
            "name": "Garage Camera Disable Status",
            "unique_id": "garage_camera_disable_status_switch",
            "object_id": "garage_camera_disable_status",
            "command_topic": STATUS_DISABLED_SET_TOPIC,
            "state_topic": STATUS_DISABLED_STATE_TOPIC,
            "payload_on": "ON",
            "payload_off": "OFF",
            "state_on": "ON",
            "state_off": "OFF",
            "icon": "mdi:eye-off-outline",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/switch/garage_camera/disable_status/config",
            json.dumps(disable_switch_config),
            qos=1,
            retain=True,
        )

        # 10. Sensor Entity -> sensor.garage_camera_polling_interval
        poll_sensor_config = {
            "name": "Garage Camera Polling Interval",
            "unique_id": "garage_camera_door_polling_interval",
            "object_id": "garage_camera_polling_interval",
            "state_topic": POLL_INTERVAL_TOPIC,
            "unit_of_measurement": "s",
            "state_class": "measurement",
            "entity_category": "diagnostic",
            "icon": "mdi:timer-sand",
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/sensor/garage_camera/polling_interval/config",
            json.dumps(poll_sensor_config),
            qos=1,
            retain=True,
        )

        # 11. Binary Sensor -> binary_sensor.garage_camera_motion
        motion_sensor_config = {
            "name": "Garage Camera Motion",
            "unique_id": "garage_camera_motion_sensor",
            "object_id": "garage_camera_motion",
            "state_topic": MOTION_TOPIC,
            "payload_on": "detected",
            "payload_off": "clear",
            "device_class": "motion",
            "availability_topic": AVAILABILITY_TOPIC,
            "payload_available": "online",
            "payload_not_available": "offline",
            "device": device_info,
        }
        self.client.publish(
            f"{self.discovery_prefix}/binary_sensor/garage_camera/motion/config",
            json.dumps(motion_sensor_config),
            qos=1,
            retain=True,
        )

        # 12+. Per-Scrypted-device Binary Sensor -> binary_sensor.garage_camera_motion_{deviceId}
        for _did in SCRYPTED_MOTION_DEVICE_IDS:
            motion_device_config = {
                "name": f"Garage Camera Motion (Camera {_did})",
                "unique_id": f"garage_camera_motion_device_{_did}",
                "object_id": f"garage_camera_motion_device_{_did}",
                "state_topic": f"{BASE_TOPIC}/motion/device/{_did}",
                "payload_on": "detected",
                "payload_off": "clear",
                "device_class": "motion",
                "availability_topic": AVAILABILITY_TOPIC,
                "payload_available": "online",
                "payload_not_available": "offline",
                "device": device_info,
            }
            self.client.publish(
                f"{self.discovery_prefix}/binary_sensor/garage_camera/motion_{_did}/config",
                json.dumps(motion_device_config),
                qos=1,
                retain=True,
            )
            print(f"[+] Published HA binary sensor for Scrypted camera {_did}: binary_sensor.garage_camera_motion_{_did}", flush=True)

        print("Home Assistant MQTT discovery published.", flush=True)

    def run(self):
        self.running = True
        print("\nStarting door tracking loop for Home Assistant...", flush=True)
        print(f"  Idle Polling Interval    : {IDLE_INTERVAL}s", flush=True)
        print(f"  Movement Polling Interval: {MOVING_INTERVAL}s", flush=True)
        print("  Press Ctrl+C to stop.\n", flush=True)

        if self.enable_web:
            try:
                self.web_server = start_web_server(port=self.web_port, host="0.0.0.0", start_updater=False)
            except Exception as e:
                print(f"Warning: Failed to start web dashboard server on port {self.web_port}: {e}", file=sys.stderr)

        temp_annotated = Path("snapshots/ha_latest_annotated.jpg")

        try:
            while self.running:
                t_now = datetime.now().strftime("%H:%M:%S")

                try:
                    img_path = take_snapshot(
                        base_url=self.webhook_url,
                        output_dir="snapshots",
                        custom_filename="ha_live.jpg",
                        timeout=5,
                    )
                except Exception as err:
                    print(f"[{t_now}] Camera snapshot error: {err}", file=sys.stderr)
                    self._smoother.reset()  # stale held-state would be misleading after a gap
                    time.sleep(IDLE_INTERVAL)
                    continue

                res = self._smoother.run(
                    image_input=img_path,
                    annotate=self.publish_camera or self.enable_web,
                    output_annotated_path=temp_annotated if (self.publish_camera or self.enable_web) else None,
                )

                pct = res["open_percent"]
                conf = res["confidence"] * 100
                inf_ms = res["inference_ms"]
                self.current_pct = pct

                # Determine dynamic motion state with jitter deadband and directional hysteresis
                if self.last_pct is None:
                    motion = "stationary"
                    ha_state = "closed" if pct <= 3 else "open"
                    self.stationary_count = 10
                else:
                    diff = pct - self.last_pct

                    # 1. Terminal boundaries (reached floor or ceiling)
                    if pct <= 3 and self.current_state != "opening" and self.commanded_state != "opening":
                        motion = "stationary"
                        ha_state = "closed"
                        self.stationary_count = min(self.stationary_count + 1, 100)
                        self.commanded_state = None
                        if self.stationary_count >= 3:
                            self.fast_polling_until = 0.0  # Confirmed closed at floor; return to IDLE mode
                    elif pct >= 95 and self.current_state != "closing" and self.commanded_state != "closing":
                        motion = "stationary"
                        ha_state = "open"
                        self.stationary_count = min(self.stationary_count + 1, 100)
                        self.commanded_state = None
                        if self.stationary_count >= 3:
                            self.fast_polling_until = 0.0  # Confirmed open at ceiling; return to IDLE mode

                    # 2. Command hold during motor startup delay
                    elif self.commanded_state and time.time() < self.commanded_until:
                        motion = self.commanded_state
                        ha_state = self.commanded_state
                        self.stationary_count = 0

                    # 3. In-flight directional hysteresis (prevents single-frame jitter from flipping state)
                    elif self.current_state == "closing":
                        if diff > 1:
                            # Reversal detected: door was commanded or tripped to open
                            motion = "opening"
                            ha_state = "opening"
                            self.stationary_count = 0
                        elif diff < 0:
                            # Actively moving downward
                            motion = "closing"
                            ha_state = "closing"
                            self.stationary_count = 0
                        else:
                            # Diff >= 0 (paused or minor sensor jitter): hold closing state
                            self.stationary_count += 1
                            if self.stationary_count < 4:
                                motion = "closing"
                                ha_state = "closing"
                            else:
                                # Truly stopped mid-travel for >= 4 frames (~3.2s)
                                motion = "stationary"
                                ha_state = "open"

                    elif self.current_state == "opening":
                        if diff < -1:
                            # Reversal detected: door was commanded or tripped to close
                            motion = "closing"
                            ha_state = "closing"
                            self.stationary_count = 0
                        elif diff > 0:
                            # Actively moving upward
                            motion = "opening"
                            ha_state = "opening"
                            self.stationary_count = 0
                        else:
                            # Diff <= 0 (paused or minor sensor jitter): hold opening state
                            self.stationary_count += 1
                            if self.stationary_count < 4:
                                motion = "opening"
                                ha_state = "opening"
                            else:
                                # Truly stopped mid-travel for >= 4 frames (~3.2s)
                                motion = "stationary"
                                ha_state = "open"

                    # 4. Stationary at rest: deadband of +/-1 to prevent idle noise triggers
                    else:
                        if diff > 1:
                            motion = "opening"
                            ha_state = "opening"
                            self.stationary_count = 0
                        elif diff < -1:
                            motion = "closing"
                            ha_state = "closing"
                            self.stationary_count = 0
                        else:
                            motion = "stationary"
                            self.stationary_count += 1
                            ha_state = "closed" if pct <= 3 else "open"

                # If door status is disabled (e.g. dawn false trigger override), lock state to closed
                if GLOBAL_STATE.status_disabled:
                    ha_state = "closed"
                    pct = 0
                    motion = "disabled"

                self.last_pct = pct
                self.current_state = ha_state

                # Check if in fast MOVING mode (due to motion, or recently pressed button)
                is_fast_mode = (
                    (time.time() < self.fast_polling_until)
                    or (motion != "stationary")
                    or (self.stationary_count < 4)
                )
                sleep_time = MOVING_INTERVAL if is_fast_mode else IDLE_INTERVAL
                mode_str = f"MOVING ({sleep_time:.1f}s)" if is_fast_mode else f"IDLE ({sleep_time:.1f}s)"

                # Publish states to MQTT
                self.client.publish(STATE_TOPIC, payload=ha_state, qos=0, retain=True)
                self.client.publish(POSITION_TOPIC, payload=str(pct), qos=0, retain=True)
                self.client.publish(CONFIDENCE_TOPIC, payload=f"{conf:.1f}", qos=0, retain=True)
                self.client.publish(INFERENCE_TOPIC, payload=f"{inf_ms:.1f}", qos=0, retain=True)
                self.client.publish(POLL_INTERVAL_TOPIC, payload=f"{sleep_time:.1f}", qos=0, retain=True)

                # Publish JSON attributes
                attrs = {
                    "last_updated": datetime.now().isoformat(),
                    "motion": motion,
                    "open_percent": pct,
                    "confidence": round(conf, 1),
                    "inference_ms": inf_ms,
                    "tag_detected": res["tag_detected"],
                    "y_position": res["y_pos"],
                    "status_disabled": GLOBAL_STATE.status_disabled,
                    "polling_interval_sec": round(sleep_time, 2),
                    "polling_mode": "moving" if is_fast_mode else "idle",
                    "poll_interval_idle": IDLE_INTERVAL,
                    "poll_interval_moving": MOVING_INTERVAL,
                    # Per-Scrypted-camera motion tracking
                    "scrypted_motion_devices": self._motion_devices,
                    "last_motion_device": self._last_motion_device,
                    "motion_active_cameras": sum(1 for v in self._motion_devices.values() if v),
                }
                self.client.publish(ATTRIBUTES_TOPIC, json.dumps(attrs), qos=0, retain=True)

                # Read annotated camera frame if available
                img_bytes = None
                if temp_annotated.exists():
                    try:
                        with open(temp_annotated, "rb") as f:
                            img_bytes = f.read()
                    except Exception as e:
                        print(f"Error reading camera frame: {e}", file=sys.stderr)

                # Update Live Webview Dashboard with current polling mode and frequency
                if self.enable_web:
                    GLOBAL_STATE.update(
                        res,
                        motion=motion,
                        jpeg_bytes=img_bytes,
                        poll_interval=sleep_time,
                        polling_mode="moving" if is_fast_mode else "idle",
                    )

                # Publish to HA MQTT camera entity
                if self.publish_camera and img_bytes:
                    self.client.publish(IMAGE_TOPIC, payload=img_bytes, qos=0, retain=False)

                # Console log
                bar_len = 20
                filled = int(bar_len * (pct / 100.0))
                bar = "#" * filled + "-" * (bar_len - filled)
                print(
                    f"[{t_now}] HA State: {ha_state:<8} | Pos: {pct:>3}% [{bar}] | Motion: {motion:<10} | Mode: {mode_str:<13} | Conf: {conf:.0f}% | Inf: {inf_ms:.1f}ms",
                    flush=True,
                )

                # Dynamic interruptible sleep: fast polling while moving/triggered, idle polling when stopped.
                # If garage door open button is pressed while sleeping in idle mode, wake_event immediately interrupts sleep!
                self.wake_event.wait(timeout=sleep_time)
                self.wake_event.clear()

        except KeyboardInterrupt:
            print("\nShutting down bridge...")
        finally:
            self.stop()

    def stop(self):
        self.running = False
        if hasattr(self, "web_server") and self.web_server:
            try:
                self.web_server.shutdown()
            except Exception:
                pass
        try:
            self.client.publish(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass
        print("Home Assistant MQTT bridge stopped.")


def main():
    parser = argparse.ArgumentParser(
        description="Run Garage Door Camera tracker as a Home Assistant MQTT Bridge."
    )
    parser.add_argument(
        "--broker",
        default=DEFAULT_MQTT_BROKER,
        help=f"MQTT broker hostname/IP (default: {DEFAULT_MQTT_BROKER})",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_MQTT_PORT,
        help=f"MQTT broker port (default: {DEFAULT_MQTT_PORT})",
    )
    parser.add_argument(
        "--user",
        default=DEFAULT_MQTT_USER,
        help="MQTT username",
    )
    parser.add_argument(
        "--password",
        default=DEFAULT_MQTT_PASSWORD,
        help="MQTT password",
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_WEBHOOK_URL,
        help="Scrypted camera webhook URL",
    )
    parser.add_argument(
        "--discovery-prefix",
        default=DEFAULT_DISCOVERY_PREFIX,
        help=f"HA discovery prefix (default: {DEFAULT_DISCOVERY_PREFIX})",
    )
    parser.add_argument(
        "--ha-url",
        default=DEFAULT_HA_URL,
        help="Home Assistant URL (e.g. http://10.0.0.100:8123) for button triggers",
    )
    parser.add_argument(
        "--ha-token",
        default=DEFAULT_HA_TOKEN,
        help="Home Assistant Long-Lived Access Token for button triggers",
    )
    parser.add_argument(
        "--trigger-button",
        default=DEFAULT_TRIGGER_BUTTON,
        help=f"HA button entity to press (default: {DEFAULT_TRIGGER_BUTTON})",
    )
    parser.add_argument(
        "--no-camera",
        action="store_true",
        help="Disable streaming annotated JPEG to HA camera entity",
    )
    parser.add_argument(
        "--web-port",
        type=int,
        default=DEFAULT_WEB_PORT,
        help=f"Port for real-time web dashboard (default: {DEFAULT_WEB_PORT})",
    )
    parser.add_argument(
        "--no-web",
        action="store_true",
        help="Disable embedded web dashboard",
    )

    args = parser.parse_args()

    print("\n" + "=" * 60, flush=True)
    print("   GARAGE CAMERA VISION TRACKER - HOME ASSISTANT BRIDGE", flush=True)
    print("=" * 60, flush=True)
    print(f"  MQTT Broker        : {args.broker}:{args.port}", flush=True)
    print(f"  Camera Webhook     : {args.url}", flush=True)
    print(f"  Discovery Prefix   : {args.discovery_prefix}", flush=True)
    print(f"  Publish Camera Feed: {not args.no_camera}", flush=True)
    print(f"  Web Dashboard Port : {args.web_port if not args.no_web else 'Disabled'}", flush=True)
    if args.ha_url:
        print(f"  HA Control URL     : {args.ha_url}", flush=True)
        print(f"  HA Trigger Button  : {args.trigger_button}", flush=True)
    print("=" * 60 + "\n", flush=True)

    bridge = HomeAssistantMQTTBridge(
        broker=args.broker,
        port=args.port,
        username=args.user,
        password=args.password,
        webhook_url=args.url,
        discovery_prefix=args.discovery_prefix,
        publish_camera=not args.no_camera,
        ha_url=args.ha_url,
        ha_token=args.ha_token,
        trigger_button=args.trigger_button,
        web_port=args.web_port,
        enable_web=not args.no_web,
    )

    bridge.connect()
    bridge.run()


if __name__ == "__main__":
    main()
