"""HomeAssistantMQTTBridge - MQTT command handling, door tracking loop, HA publishing."""
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

import paho.mqtt.client as mqtt
import requests

from backend.state import GLOBAL_STATE
from backend.vision.detector import DetectionSmoother, save_calibration
from backend.vision.snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

from . import calibration as cal
from .config import (
    AVAILABILITY_TOPIC,
    ATTRIBUTES_TOPIC,
    BASE_TOPIC,
    CALIBRATE_CLOSED_TOPIC,
    CALIBRATE_OPEN_TOPIC,
    COMMAND_TOPIC,
    CONFIDENCE_TOPIC,
    DEFAULT_DISCOVERY_PREFIX,
    DEFAULT_HA_TOKEN,
    DEFAULT_HA_URL,
    DEFAULT_MQTT_BROKER,
    DEFAULT_MQTT_CLIENT_ID,
    DEFAULT_MQTT_PASSWORD,
    DEFAULT_MQTT_PORT,
    DEFAULT_MQTT_USER,
    DEFAULT_TRIGGER_BUTTON,
    DEFAULT_WEB_ENABLED,
    DEFAULT_WEB_PORT,
    IDLE_INTERVAL,
    IMAGE_TOPIC,
    INFERENCE_TOPIC,
    MOTION_TOPIC,
    MOVING_INTERVAL,
    POLL_INTERVAL_TOPIC,
    POSITION_TOPIC,
    SCAN_TOPIC,
    SCRYPTED_MOTION_DEVICE_IDS,
    SCRYPTED_MOTION_TOPICS,
    STATE_TOPIC,
    STATUS_DISABLED_SET_TOPIC,
    STATUS_DISABLED_STATE_TOPIC,
    TRIGGER_FAST_POLL_DURATION,
    TRIGGER_TOPIC,
)
from .discovery import publish_discovery
from .motion import MotionTracker, device_id_for_topic, is_motion_topic, parse_motion


class HomeAssistantMQTTBridge:
    def __init__(
        self,
        broker: str = DEFAULT_MQTT_BROKER,
        port: int = DEFAULT_MQTT_PORT,
        client_id: str = DEFAULT_MQTT_CLIENT_ID,
        username: str = DEFAULT_MQTT_USER,
        password: str = DEFAULT_MQTT_PASSWORD,
        webhook_url: str = DEFAULT_WEBHOOK_URL,
        discovery_prefix: str = DEFAULT_DISCOVERY_PREFIX,
        publish_camera: bool = True,
        ha_url: str = DEFAULT_HA_URL,
        ha_token: str = DEFAULT_HA_TOKEN,
        trigger_button: str = DEFAULT_TRIGGER_BUTTON,
        web_port: int = DEFAULT_WEB_PORT,
        enable_web: bool = DEFAULT_WEB_ENABLED,
    ):
        self.broker = broker
        self.port = port
        self.client_id = client_id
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
        self.fast_polling_source = "none"  # "motion" | "button" | "none"
        self.wake_event = threading.Event()
        self._smoother = DetectionSmoother(miss_threshold=4)
        self._motion = MotionTracker(SCRYPTED_MOTION_DEVICE_IDS)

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
            client_id=self.client_id,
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

    # ------------------------------------------------------------------
    # Fast polling mode control
    # ------------------------------------------------------------------

    def trigger_fast_polling(self, duration: float = TRIGGER_FAST_POLL_DURATION, source: str = "button"):
        """Switches to fast (MOVING) polling for `duration` seconds and wakes the loop.

        Args:
            duration: How long to stay in fast polling mode.
            source: 'button' (HA button press) or 'motion' (Scrypted motion feed).
        """
        self.fast_polling_until = max(self.fast_polling_until, time.time() + duration)
        self.fast_polling_source = source
        self.stationary_count = 0

        if source == "motion":
            # Motion detected via Scrypted camera - publish to MQTT for HA automations
            print(f"[+] Motion detected via camera! Switching to MOVING polling mode ({MOVING_INTERVAL}s) for {duration:.0f}s.", flush=True)
            self.client.publish(MOTION_TOPIC, payload="detected", qos=1, retain=True)
        else:
            print(f"[*] Button triggered! Switched to MOVING polling mode ({MOVING_INTERVAL}s) for {duration:.0f}s.", flush=True)

        self.wake_event.set()

    def stop_fast_polling(self, reason: str = "motion cleared"):
        """Returns to normal (IDLE) polling when motion reports false and all cameras are quiet."""
        if self.fast_polling_source != "motion":
            return  # Don't cancel fast polling started by a button press
        self.fast_polling_until = 0.0
        self.fast_polling_source = "none"
        self.stationary_count = 4

        # Reset the web dashboard fast-mode flags so the frontend flips back to IDLE
        if self.enable_web:
            GLOBAL_STATE.fast_polling_until = 0.0
            GLOBAL_STATE.polling_mode = "idle"
            GLOBAL_STATE.current_poll_interval = IDLE_INTERVAL

        print(f"[*] {reason} - returning to IDLE polling mode ({IDLE_INTERVAL}s).", flush=True)
        self.wake_event.set()

    # ------------------------------------------------------------------
    # MQTT callbacks
    # ------------------------------------------------------------------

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

        # Subscribe to Scrypted motion topics: /{camera_id}/motionDetected ("true"/"false")
        for topic in SCRYPTED_MOTION_TOPICS:
            client.subscribe(topic, qos=1)
            print(f"[+] Subscribed to motion topic: {topic} (device {device_id_for_topic(topic)})", flush=True)

        client.publish(AVAILABILITY_TOPIC, payload="online", qos=1, retain=True)
        client.publish(
            STATUS_DISABLED_STATE_TOPIC,
            payload="ON" if GLOBAL_STATE.status_disabled else "OFF",
            qos=1,
            retain=True,
        )
        client.publish(POLL_INTERVAL_TOPIC, payload=f"{IDLE_INTERVAL:.1f}", qos=0, retain=True)
        client.publish(MOTION_TOPIC, payload="clear", qos=1, retain=True)
        publish_discovery(self.client, self.discovery_prefix, self.publish_camera)

    def _handle_motion(self, topic: str, payload: str):
        """Scrypted motion feed: 'true' -> fast polling, 'false' -> normal polling."""
        device_id = device_id_for_topic(topic)
        active = parse_motion(payload)

        active_count = self._motion.update(device_id, active)
        per_device_topic = f"{BASE_TOPIC}/motion/device/{device_id}" if device_id is not None else None

        if active:
            print(f"[+] Motion detected via camera {device_id or '?'} ({active_count} active camera(s)). Switching to fast polling...", flush=True)
            self.client.publish(MOTION_TOPIC, payload="detected", qos=1, retain=True)
            if per_device_topic:
                self.client.publish(per_device_topic, payload="detected", qos=1, retain=True)
            # Show motion on the web dashboard
            if self.enable_web and GLOBAL_STATE.motion != "motion_detected":
                GLOBAL_STATE.motion = "motion_detected"
                GLOBAL_STATE.broadcast_ws()
            self.trigger_fast_polling(source="motion")
        else:
            print(f"[+] Motion cleared via camera {device_id or '?'} ({active_count} active camera(s)).", flush=True)
            if per_device_topic:
                self.client.publish(per_device_topic, payload="clear", qos=1, retain=True)
            # Only leave fast mode when NO camera reports motion
            if not self._motion.any_active:
                self.client.publish(MOTION_TOPIC, payload="clear", qos=1, retain=True)
                if self.enable_web and GLOBAL_STATE.motion == "motion_detected":
                    GLOBAL_STATE.motion = "stationary"
                self.stop_fast_polling()
                if self.enable_web:
                    GLOBAL_STATE.broadcast_ws()

    def _on_message(self, client, userdata, msg):
        """Handles incoming command & trigger payloads from Home Assistant."""
        try:
            topic = msg.topic
            payload = msg.payload.decode("utf-8").strip().upper()
            print(f"Received MQTT command on '{topic}': '{payload}' (current door state: {self.current_state}, {self.current_pct}%)", flush=True)

            # Scrypted motion detection: /{camera_id}/motionDetected -> "true" / "false"
            if is_motion_topic(topic):
                self._handle_motion(topic, payload)
                return

            if topic == SCAN_TOPIC:
                print("[*] Scan on demand triggered via MQTT. Waking loop...", flush=True)
                self.wake_event.set()
                return

            if topic == CALIBRATE_CLOSED_TOPIC:
                print("[*] Calibrate CLOSED triggered via MQTT.", flush=True)
                cal.calibrate_closed(self.client, self._smoother, self.webhook_url, self.wake_event)
                return

            if topic == CALIBRATE_OPEN_TOPIC:
                print("[*] Calibrate OPEN triggered via MQTT.", flush=True)
                cal.calibrate_open(self.client, self._smoother, self.webhook_url, self.wake_event)
                return

            if topic == STATUS_DISABLED_SET_TOPIC:
                disabled = payload in ["ON", "TRUE", "1", "DISABLE", "DISABLED"]
                print(f"[*] Status disabled = {disabled} requested via MQTT.", flush=True)
                self.handle_status_disabled(disabled)
                return

            # When the garage door button is pressed, immediately switch to fast mode!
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
        print(
            f"Connecting to MQTT broker at {self.broker}:{self.port} as '{self.client_id}' (user: {self.username or 'anonymous'})...",
            flush=True,
        )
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

    # ------------------------------------------------------------------
    # Web dashboard
    # ------------------------------------------------------------------

    def _start_web_server(self):
        """Start the embedded dashboard, or return None when it is disabled.

        The web stack is imported inside this method on purpose: with the
        dashboard switched off, FastAPI/uvicorn never enter the process.
        """
        if not self.enable_web:
            return None
        try:
            from backend.web.web_dashboard import start_web_server

            return start_web_server(port=self.web_port, host="0.0.0.0", start_updater=False)
        except Exception as e:
            print(f"Warning: Failed to start web dashboard server on port {self.web_port}: {e}", file=sys.stderr)
            return None

    # ------------------------------------------------------------------
    # Main tracking loop
    # ------------------------------------------------------------------

    def run(self):
        self.running = True
        print("\nStarting door tracking loop for Home Assistant...", flush=True)
        print(f"  Idle Polling Interval    : {IDLE_INTERVAL}s", flush=True)
        print(f"  Movement Polling Interval: {MOVING_INTERVAL}s", flush=True)
        print("  Press Ctrl+C to stop.\n", flush=True)

        self.web_server = self._start_web_server()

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
                if pct is None:
                    # Invalid detection (miss or plausibility rejection):
                    # hold the last seen position so None never reaches the
                    # hysteresis arithmetic below or the MQTT payloads.
                    # Staleness is signalled in the attributes published
                    # below via "valid" and "status" (tag_detected alone is
                    # not enough: it stays True for a rejected detection).
                    pct = self.last_pct if self.last_pct is not None else self.current_pct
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
                            self.fast_polling_source = "none"
                    elif pct >= 95 and self.current_state != "closing" and self.commanded_state != "closing":
                        motion = "stationary"
                        ha_state = "open"
                        self.stationary_count = min(self.stationary_count + 1, 100)
                        self.commanded_state = None
                        if self.stationary_count >= 3:
                            self.fast_polling_until = 0.0  # Confirmed open at ceiling; return to IDLE mode
                            self.fast_polling_source = "none"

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
                    "valid": res.get("valid", True),
                    "status": res.get("status"),
                    "y_position": res["y_pos"],
                    "status_disabled": GLOBAL_STATE.status_disabled,
                    "polling_interval_sec": round(sleep_time, 2),
                    "polling_mode": "moving" if is_fast_mode else "idle",
                    "poll_interval_idle": IDLE_INTERVAL,
                    "poll_interval_moving": MOVING_INTERVAL,
                    # Per-Scrypted-camera motion tracking
                    "scrypted_motion_devices": self._motion.devices,
                    "last_motion_device": self._motion.last_device,
                    "motion_active_cameras": self._motion.active_count,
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
