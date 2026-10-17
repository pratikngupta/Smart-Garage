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
import paho.mqtt.client as mqtt
import requests

from detector import detect_garage_status, DetectionSmoother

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
ATTRIBUTES_TOPIC = f"{BASE_TOPIC}/door/attributes"
CONFIDENCE_TOPIC = f"{BASE_TOPIC}/door/confidence"
INFERENCE_TOPIC = f"{BASE_TOPIC}/door/inference_ms"
IMAGE_TOPIC = f"{BASE_TOPIC}/annotated/image"

# Polling intervals
IDLE_INTERVAL = float(os.environ.get("POLL_INTERVAL_IDLE", "3.0"))  # Seconds when stationary
MOVING_INTERVAL = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))  # Seconds when moving
TRIGGER_FAST_POLL_DURATION = float(os.environ.get("TRIGGER_FAST_POLL_DURATION", "30.0"))  # Fast mode duration after button trigger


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
        self.stationary_count = 0

    def trigger_fast_polling(self, duration: float = TRIGGER_FAST_POLL_DURATION):
        """Switches immediately to POLL_INTERVAL_MOVING mode for duration seconds and wakes up loop."""
        self.fast_polling_until = max(self.fast_polling_until, time.time() + duration)
        self.stationary_count = 0
        print(f"[*] Button triggered! Switched to MOVING polling mode ({MOVING_INTERVAL}s) for {duration:.0f}s.", flush=True)
        self.wake_event.set()

    def _on_connect(self, client, userdata, flags, rc, properties=None):
        print(f"Connected to MQTT broker (rc: {rc})")
        # Subscribe to command & trigger topics from HA
        client.subscribe(COMMAND_TOPIC, qos=1)
        client.subscribe(TRIGGER_TOPIC, qos=1)
        client.subscribe(f"{BASE_TOPIC}/door/trigger", qos=1)
        client.publish(AVAILABILITY_TOPIC, payload="online", qos=1, retain=True)
        self.publish_discovery()

    def _on_message(self, client, userdata, msg):
        """Handles incoming command & trigger payloads from Home Assistant."""
        try:
            topic = msg.topic
            payload = msg.payload.decode("utf-8").strip().upper()
            print(f"Received MQTT command on '{topic}': '{payload}' (current door state: {self.current_state}, {self.current_pct}%)", flush=True)

            # When the garage door button is pressed, immediately switch to POLL_INTERVAL_MOVING mode!
            self.trigger_fast_polling()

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

                # Determine dynamic motion state with jitter deadband
                if self.last_pct is None:
                    motion = "stationary"
                    if pct <= 3:
                        ha_state = "closed"
                    elif pct >= 95:
                        ha_state = "open"
                    else:
                        ha_state = "open"
                else:
                    diff = pct - self.last_pct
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
                        if pct <= 3:
                            ha_state = "closed"
                        else:
                            ha_state = "open"

                # If door status is disabled (e.g. dawn false trigger override), lock state to closed
                if GLOBAL_STATE.status_disabled:
                    ha_state = "closed"
                    pct = 0
                    motion = "disabled"

                self.last_pct = pct
                self.current_state = ha_state

                # Publish states to MQTT
                self.client.publish(STATE_TOPIC, payload=ha_state, qos=0, retain=True)
                self.client.publish(POSITION_TOPIC, payload=str(pct), qos=0, retain=True)
                self.client.publish(CONFIDENCE_TOPIC, payload=f"{conf:.1f}", qos=0, retain=True)
                self.client.publish(INFERENCE_TOPIC, payload=f"{inf_ms:.1f}", qos=0, retain=True)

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

                # Update Live Webview Dashboard
                if self.enable_web:
                    GLOBAL_STATE.update(res, motion=motion, jpeg_bytes=img_bytes)

                # Publish to HA MQTT camera entity
                if self.publish_camera and img_bytes:
                    self.client.publish(IMAGE_TOPIC, payload=img_bytes, qos=0, retain=False)

                # Check if in fast MOVING mode (due to motion, or recently pressed button)
                is_fast_mode = (
                    (time.time() < self.fast_polling_until)
                    or (motion != "stationary")
                    or (self.stationary_count < 3)
                )
                sleep_time = MOVING_INTERVAL if is_fast_mode else IDLE_INTERVAL
                mode_str = f"MOVING ({sleep_time:.1f}s)" if is_fast_mode else f"IDLE ({sleep_time:.1f}s)"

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
