#!/usr/bin/env python3
"""
Home Assistant MQTT Integration for Garage Camera Door Tracker

Publishes auto-discovery topics and live status to Home Assistant:
- cover.garage_door (device_class: garage, position 0-100%, states: closed/open/opening/closing)
- sensor.garage_door_detection_confidence
- camera.garage_door_annotated (live visual image with overlay)
"""

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

import cv2
import paho.mqtt.client as mqtt

from detector import detect_garage_status
from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

# MQTT Configuration Defaults
DEFAULT_MQTT_BROKER = os.environ.get("MQTT_BROKER", "localhost")
DEFAULT_MQTT_PORT = int(os.environ.get("MQTT_PORT", "1883"))
DEFAULT_MQTT_USER = os.environ.get("MQTT_USER", "")
DEFAULT_MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "")
DEFAULT_DISCOVERY_PREFIX = os.environ.get("MQTT_DISCOVERY_PREFIX", "homeassistant")

# Topic Base
BASE_TOPIC = "garage_camera"
AVAILABILITY_TOPIC = f"{BASE_TOPIC}/status"
STATE_TOPIC = f"{BASE_TOPIC}/door/state"
POSITION_TOPIC = f"{BASE_TOPIC}/door/position"
ATTRIBUTES_TOPIC = f"{BASE_TOPIC}/door/attributes"
CONFIDENCE_TOPIC = f"{BASE_TOPIC}/door/confidence"
IMAGE_TOPIC = f"{BASE_TOPIC}/annotated/image"

# Polling intervals
IDLE_INTERVAL = float(os.environ.get("POLL_INTERVAL_IDLE", "3.0"))  # Seconds when stationary
MOVING_INTERVAL = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))  # Seconds when moving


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
    ):
        self.broker = broker
        self.port = port
        self.username = username
        self.password = password
        self.webhook_url = webhook_url
        self.discovery_prefix = discovery_prefix
        self.publish_camera = publish_camera

        self.client = mqtt.Client(
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
            client_id="garage_vision_tracker",
        )
        if self.username:
            self.client.username_pw_set(self.username, self.password)

        # Set LWT (Last Will and Testament) so HA marks entity offline if service crashes
        self.client.will_set(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)

        self.running = False
        self.last_pct: Optional[int] = None
        self.stationary_count = 0

    def connect(self):
        print(f"Connecting to MQTT broker at {self.broker}:{self.port}...")
        self.client.connect(self.broker, self.port, keepalive=60)
        self.client.loop_start()

        # Mark available
        self.client.publish(AVAILABILITY_TOPIC, payload="online", qos=1, retain=True)
        print("Connected! Publishing Home Assistant auto-discovery configs...")
        self.publish_discovery()

    def publish_discovery(self):
        """Publishes Home Assistant MQTT Discovery payloads for Cover, Sensor & Camera."""
        device_info = {
            "identifiers": ["garage_camera_door_tracker"],
            "name": "Garage Door Camera Vision",
            "model": "Vision AI Door Tracker",
            "manufacturer": "Scrypted Vision",
            "sw_version": "1.0.0",
        }

        # 1. Cover Entity (Camera Vision) -> cover.garage_camera_vision
        cover_config = {
            "name": "Garage Camera Vision",
            "unique_id": "garage_camera_vision_door",
            "object_id": "garage_camera_vision",
            "device_class": "garage",
            "state_topic": STATE_TOPIC,
            "position_topic": POSITION_TOPIC,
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

        # 2. Position Sensor -> sensor.garage_camera_position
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

        # 3. Camera Entity (Annotated Feed)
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

        print("Home Assistant MQTT discovery published.")

    def run(self):
        self.running = True
        print("\nStarting door tracking loop for Home Assistant...")
        print(f"  Idle Polling Interval   : {IDLE_INTERVAL}s")
        print(f"  Movement Polling Interval: {MOVING_INTERVAL}s")
        print("  Press Ctrl+C to stop.\n")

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
                    time.sleep(IDLE_INTERVAL)
                    continue

                res = detect_garage_status(
                    image_input=img_path,
                    annotate=self.publish_camera,
                    output_annotated_path=temp_annotated if self.publish_camera else None,
                )

                pct = res["open_percent"]
                conf = res["confidence"] * 100

                # Determine dynamic motion state
                if self.last_pct is None:
                    motion = "stationary"
                    if pct <= 3:
                        ha_state = "closed"
                    elif pct >= 95:
                        ha_state = "open"
                    else:
                        ha_state = "open"
                else:
                    if pct > self.last_pct + 1:
                        motion = "opening"
                        ha_state = "opening"
                        self.stationary_count = 0
                    elif pct < self.last_pct - 1:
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

                self.last_pct = pct

                # Publish states to MQTT
                self.client.publish(STATE_TOPIC, payload=ha_state, qos=0, retain=True)
                self.client.publish(POSITION_TOPIC, payload=str(pct), qos=0, retain=True)
                self.client.publish(CONFIDENCE_TOPIC, payload=f"{conf:.1f}", qos=0, retain=True)

                # Publish JSON attributes
                attrs = {
                    "last_updated": datetime.now().isoformat(),
                    "motion": motion,
                    "open_percent": pct,
                    "confidence": round(conf, 1),
                    "tag_detected": res["tag_detected"],
                    "y_position": res["y_pos"],
                }
                self.client.publish(ATTRIBUTES_TOPIC, json.dumps(attrs), qos=0, retain=True)

                # Publish annotated camera frame if available
                if self.publish_camera and temp_annotated.exists():
                    try:
                        with open(temp_annotated, "rb") as f:
                            img_bytes = f.read()
                        self.client.publish(IMAGE_TOPIC, payload=img_bytes, qos=0, retain=False)
                    except Exception as e:
                        print(f"Error publishing camera frame: {e}", file=sys.stderr)

                # Log
                bar_len = 20
                filled = int(bar_len * (pct / 100.0))
                bar = "#" * filled + "-" * (bar_len - filled)
                print(
                    f"[{t_now}] HA State: {ha_state:<8} | Pos: {pct:>3}% [{bar}] | Motion: {motion:<10} | Conf: {conf:.0f}%"
                )

                # Dynamic sleep: poll faster when opening/closing, slower when idle
                sleep_time = MOVING_INTERVAL if motion != "stationary" or self.stationary_count < 3 else IDLE_INTERVAL
                time.sleep(sleep_time)

        except KeyboardInterrupt:
            print("\nShutting down bridge...")
        finally:
            self.stop()

    def stop(self):
        self.running = False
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
        "--no-camera",
        action="store_true",
        help="Disable streaming annotated JPEG to HA camera entity",
    )

    args = parser.parse_args()

    bridge = HomeAssistantMQTTBridge(
        broker=args.broker,
        port=args.port,
        username=args.user,
        password=args.password,
        webhook_url=args.url,
        discovery_prefix=args.discovery_prefix,
        publish_camera=not args.no_camera,
    )

    bridge.connect()
    bridge.run()


if __name__ == "__main__":
    main()
