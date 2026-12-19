"""HomeAssistantMQTTBridge - MQTT command handling, door tracking loop, HA publishing."""
import contextlib
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import paho.mqtt.client as mqtt
import requests

from backend.resilience.mailbox import Mailbox
from backend.resilience.offthread import TaskRunner
from backend.resilience.retry import retry_call
from backend.state import GLOBAL_STATE
from backend.vision.detector import detect_garage_status, load_calibration, save_calibration
from backend.vision.door_state import (
    Command,
    DoorStateMachine,
    DoorStateConfig,
    Observation,
)
from backend.vision.position import PositionEstimator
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
    DIAGNOSTICS_TOPIC,
    DOOR_AVAILABILITY_TOPIC,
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


# Calibration keys that move the position ruler. A change in any of them means
# positions already measured are not comparable, so the state machine is
# rebuilt and the estimator window dropped. Keys that do not move the ruler
# (corridors, updated_at, status_disabled, ...) must not trigger that rebuild:
# every save stamps updated_at, so comparing the whole mapping would wipe
# confirmed state on every save.
#
# ``reference_resolution`` is the size declared by the calibration itself, not
# the camera's live frame size: detect_garage_status does not report frame
# dimensions, so the bridge only ever sees a resolution when someone
# recalibrates. A camera whose frame size changes underneath the bridge without
# a recalibration is not observed here at all; those frames reach the state
# machine only if the detector's plausibility gate (Task 6) lets them through.
_RULER_KEYS = (
    "y_closed",
    "y_open",
    "reference_resolution",
    "closed_deadband_percent",
    "open_deadband_percent",
    "motion_deadband_percent",
    "position_window",
)


# Sentinel for "the state machine has no state the cover can express". The
# cover declares only open/opening/closed/closing, so this value is never
# published to STATE_TOPIC: Home Assistant has no mapping for it. Keyed on the
# RESOLVED ha_state, not on door_state.ha_state, because _resolve_publish
# applies the status_disabled override last: a disabled door resolves to
# "closed" even while the machine itself has nothing to map.
#
# This is not a cold-start-only condition. The machine only maps near the
# endpoints, so a door anywhere between them stays unmapped for its whole
# journey; nothing here may treat it as "no evidence".
UNMAPPED_STATE = "unknown"

# Debounce for OPEN commands: the trigger is a wall-button-style toggle, so a
# duplicate OPEN arriving while the door is starting to open would press it
# again and reverse the door back down. Retries inside this window are
# swallowed; a genuine retry after a failed move (the state machine faults at
# travel_timeout_sec) still goes through.
OPEN_PRESS_DEBOUNCE_SEC = 20.0


# Consecutive snapshot failures before the cover is declared offline. Each
# failed frame costs a full IDLE_INTERVAL (3s by default), so three failures is
# roughly nine seconds of dead camera: enough to ride out a single transient
# blip without flapping the cover, short enough that a persistently dead camera
# does not keep reporting a stale position for long. The state machine's miss
# ladder does see a dead camera now (the failure path feeds it a miss
# observation), but it cannot carry this policy: the ladder fires on every
# miss -- camera failure or detection miss alike -- so it never counts
# consecutive snapshot failures or flips back online on the first success the
# way this counter does.
SNAPSHOT_FAILURE_LIMIT = 3


def _position_window(calibration: dict) -> int:
    """Read position_window as a positive int, refusing every other shape.

    deque(maxlen=...) only rejects two of the three bad shapes a hand-edited
    calibration can hold: "5" raises TypeError and a negative raises ValueError,
    but None is legal and means *unbounded*, so it would be accepted silently
    and yield a window that grows for the life of the process -- a slow leak
    rather than a crash. Validating here makes all three fail the same way, at
    the point the value is read, so the caller's guard rejects them alike.
    """
    window = calibration.get("position_window", 1)
    if not isinstance(window, int) or window < 1:
        raise ValueError(f"position_window must be a positive int, got {window!r}")
    return window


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
        self._motion = MotionTracker(SCRYPTED_MOTION_DEVICE_IDS)

        # Door-state tracking: deadbands come from calibration.json, positions
        # are median-filtered, and one DetectionResult becomes one Observation.
        # Snapshot, not reference: load_calibration() returns the module cache
        # and save_calibration() mutates that same object in place, so a stored
        # reference would already show every save and the change could never
        # be observed.
        self._calibration = dict(load_calibration())
        self._state_config = DoorStateConfig.from_calibration(self._calibration)
        self._state_machine = DoorStateMachine(self._state_config)
        self._estimator = PositionEstimator(window=_position_window(self._calibration))
        # Operator intent waiting to be handed to the state machine; the poll
        # loop drains it each frame. The Mailbox closes the read-clear race:
        # the MQTT thread submits and the loop thread drains under one lock,
        # so a command arriving between the read and the clear can no longer
        # be lost. Last submission wins, matching the old slot's intent.
        self._command_mailbox = Mailbox()
        # Blocking external calls (the HA garage button press, the calibration
        # handlers) run here instead of on the MQTT callback thread: one slow
        # peer must not delay every other command. One worker serializes them.
        self._task_runner = TaskRunner()
        # Cold start has no position to report yet: publishing before the first
        # valid detection would fabricate "closed" at 0%.
        self._seen_valid = False
        # Consecutive snapshot failures, the give-up policy behind the cover's
        # availability topic. The state machine cannot count these: its miss
        # ladder now fires on a camera failure, but it also fires on detection
        # misses and has no notion of consecutive snapshot failures, so this
        # counter remains the only thing that can drive availability.
        self._consecutive_snapshot_failures = 0

        # Set configured polling frequencies on GLOBAL_STATE for web dashboard
        GLOBAL_STATE.poll_interval_idle = IDLE_INTERVAL
        GLOBAL_STATE.poll_interval_moving = MOVING_INTERVAL
        GLOBAL_STATE.current_poll_interval = IDLE_INTERVAL
        GLOBAL_STATE.polling_mode = "idle"

        # Connect web dashboard trigger button to fast polling
        GLOBAL_STATE.register_trigger_callback(self.trigger_fast_polling)
        GLOBAL_STATE.ha_configured = bool(self.ha_url and self.ha_token)

        self.client = mqtt.Client(
            # paho-mqtt exposes CallbackAPIVersion at runtime; the type stubs
            # for older paho releases do not re-export it.
            callback_api_version=mqtt.CallbackAPIVersion.VERSION2,  # pyright: ignore[reportPrivateImportUsage]
            client_id=self.client_id,
        )
        if self.username:
            self.client.username_pw_set(self.username, self.password)

        # Set callbacks
        self.client.on_connect = self._on_connect
        self.client.on_message = self._on_message

        # Set LWT so HA marks entity offline if service terminates. The cover
        # has its own topic, so it needs its own will: without it a crash or a
        # lost broker connection leaves DOOR_AVAILABILITY_TOPIC retained at
        # "online" and Home Assistant shows the cover available for ever.
        self.client.will_set(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)
        self.client.will_set(DOOR_AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)

        self.running = False
        self.current_state = "closed"
        self.current_pct = 0
        self._last_open_press_at = 0.0

    def _refresh_calibration(self) -> None:
        """Adopt a changed calibration and drop positions measured under the old one.

        A new calibration moves y_closed/y_open, so everything already in the
        estimator window was measured against a different ruler and must not be
        medianed with new readings. This replaces the smoother.reset() the
        calibration handlers used to call. Only the keys in _RULER_KEYS count:
        save_calibration() stamps updated_at on every save, so comparing the
        whole mapping would rebuild the machine (wiping confirmed state, the
        command window and the miss ladder) on any save at all.

        An unusable calibration is rejected rather than propagated: a
        hand-edited calibration.json can misorder the stall invariant or hold
        a value of the wrong type, and DoorStateConfig.from_calibration raises
        ValueError or TypeError on those, and this runs
        every frame from a poll loop with no generic per-frame handler. Letting
        it escape would kill the tracking thread for good, so the previous
        ruler is kept and the rejection is reported.
        """
        calibration = load_calibration()
        if {k: calibration.get(k) for k in _RULER_KEYS} == {
            k: self._calibration.get(k) for k in _RULER_KEYS
        }:
            return
        # Construct into locals, then commit. Assigning as we go would leave
        # the bridge holding a new state machine and calibration against an old
        # estimator if the PositionEstimator construction below raised -- the
        # half-committed drift the rejection exists to prevent.
        try:
            state_config = DoorStateConfig.from_calibration(calibration)
            state_machine = DoorStateMachine(state_config)
            # Rebuild rather than reset(): position_window fixes the estimator's
            # maxlen at construction, so reset() alone would drop the history
            # while silently keeping the previous window size. _position_window
            # refuses "5", null and negatives alike, so all three reach this
            # guard the same way from_calibration does.
            estimator = PositionEstimator(window=_position_window(calibration))
        except (ValueError, TypeError) as exc:
            # TypeError covers a hand-edited value of the wrong type (e.g.
            # "stall_frames": "fast"): the untyped dataclass accepts it, and the
            # stall comparison raises instead. Same thread-death vector.
            print(
                f"[!] Calibration change rejected, keeping the previous ruler: {exc}",
                flush=True,
            )
            return
        # Snapshot again: the cache object stays alive and is mutated in place
        # by the next save.
        self._calibration = dict(calibration)
        self._state_config = state_config
        self._state_machine = state_machine
        self._estimator = estimator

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

    def _has_evidence(self) -> bool:
        """True once this process has produced a valid frame, or status is off.

        Monotonic in _seen_valid, so it means "has ever", not "is currently".
        Shared by the connect-time seed and the per-frame publish so the two can
        never disagree about what the cover's availability topic means.
        """
        return self._seen_valid or GLOBAL_STATE.status_disabled

    def _note_snapshot_failure(self, t_now: str) -> None:
        """Count a snapshot failure and take the cover offline once they pile up.

        A single transient blip must not flap the cover, so the topic flips only
        on the SNAPSHOT_FAILURE_LIMIT'th consecutive failure. Published here
        rather than by the per-frame publish because this path continues before
        that code runs; the last retained "online" would otherwise stand while
        the camera stays dead and the cover keeps reporting a stale position.
        """
        self._consecutive_snapshot_failures += 1
        if self._consecutive_snapshot_failures == SNAPSHOT_FAILURE_LIMIT:
            print(
                f"[{t_now}] {SNAPSHOT_FAILURE_LIMIT} consecutive snapshot "
                "failures - marking the cover offline",
                file=sys.stderr,
            )
            self.client.publish(
                DOOR_AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True
            )

    def _note_snapshot_success(self) -> None:
        """Clear the failure counter and bring the cover back on the first success.

        Only republishes when the counter was non-zero: during healthy running
        the per-frame publish already owns this topic, and republishing every
        frame would put a retained qos-1 message on the wire each cycle.

        The payload keys on evidence, like the per-frame publish, not on the
        counter. A camera that was dead before this process ever produced a
        valid frame reaches here with _seen_valid still False, and an unguarded
        "online" would put the cover back on the wire only for the same frame's
        per-frame publish to take it straight back off -- a same-frame flicker.
        """
        if not self._consecutive_snapshot_failures:
            return
        self._consecutive_snapshot_failures = 0
        self.client.publish(
            DOOR_AVAILABILITY_TOPIC,
            payload="online" if self._has_evidence() else "offline",
            qos=1,
            retain=True,
        )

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
        # Seed the cover's topic from current evidence so a first run against an
        # empty broker does not leave the cover without any availability payload
        # until the first frame completes.
        client.publish(
            DOOR_AVAILABILITY_TOPIC,
            payload="online" if self._has_evidence() else "offline",
            qos=1,
            retain=True,
        )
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
                # Off the callback thread: the handler blocks on a snapshot
                # fetch, and one slow camera must not delay other commands.
                self._task_runner.submit(
                    lambda: cal.calibrate_closed(self.client, self.webhook_url, self.wake_event)
                )
                return

            if topic == CALIBRATE_OPEN_TOPIC:
                print("[*] Calibrate OPEN triggered via MQTT.", flush=True)
                self._task_runner.submit(
                    lambda: cal.calibrate_open(self.client, self.webhook_url, self.wake_event)
                )
                return

            if topic == STATUS_DISABLED_SET_TOPIC:
                disabled = payload in ["ON", "TRUE", "1", "DISABLE", "DISABLED"]
                print(f"[*] Status disabled = {disabled} requested via MQTT.", flush=True)
                self.handle_status_disabled(disabled)
                return

            if topic == COMMAND_TOPIC:
                prev_state = self.current_state
                now = time.monotonic()

                if payload in ["OPEN", "OPENING"]:
                    if not self._has_evidence():
                        print(
                            "No valid frame yet; ignoring OPEN to avoid a blind toggle.",
                            flush=True,
                        )
                    elif prev_state in ("open", "opening") or self.current_pct >= 90:
                        print("Door is already open/opening; ignoring OPEN command.", flush=True)
                    elif now - self._last_open_press_at < OPEN_PRESS_DEBOUNCE_SEC:
                        print("Duplicate OPEN within debounce; ignoring command.", flush=True)
                    else:
                        self._last_open_press_at = now
                        self.trigger_fast_polling()
                        self.current_state = "opening"
                        self._command_mailbox.submit(
                            Command(kind="open", direction="opening", at=now)
                        )
                        self.client.publish(STATE_TOPIC, payload="opening", qos=0, retain=True)
                        if self.enable_web:
                            GLOBAL_STATE.motion = "opening"
                            GLOBAL_STATE.status = "OPENING"
                            GLOBAL_STATE.broadcast_ws()
                        self._task_runner.submit(lambda: self.trigger_garage_button())
                elif payload in ["CLOSE", "CLOSING"]:
                    if not self._has_evidence():
                        print(
                            "No valid frame yet; ignoring CLOSE to avoid a blind toggle.",
                            flush=True,
                        )
                    elif prev_state in ("closed", "closing") and self.current_pct <= 10:
                        print("Door is already closed/closing; ignoring CLOSE command.", flush=True)
                    else:
                        self.trigger_fast_polling()
                        self.current_state = "closing"
                        self._command_mailbox.submit(
                            Command(kind="close", direction="closing", at=now)
                        )
                        self.client.publish(STATE_TOPIC, payload="closing", qos=0, retain=True)
                        if self.enable_web:
                            GLOBAL_STATE.motion = "closing"
                            GLOBAL_STATE.status = "CLOSING"
                            GLOBAL_STATE.broadcast_ws()
                        self._task_runner.submit(lambda: self.trigger_garage_button())
                elif payload == "STOP":
                    self.trigger_fast_polling()
                    self._command_mailbox.submit(Command(kind="stop", at=now))
                    self.current_state = (
                        "open"
                        if self.current_pct > self._state_config.closed_deadband_percent
                        else "closed"
                    )
                    if prev_state in ("opening", "closing"):
                        self._task_runner.submit(lambda: self.trigger_garage_button())
            elif "trigger" in topic:
                self.trigger_fast_polling()
                self._command_mailbox.submit(Command(kind="trigger", at=time.monotonic()))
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
        """Triggers the garage door button in Home Assistant if configured.

        Transient failures (timeout, connection error, HTTP >= 500) raise
        RuntimeError so retry_call can rerun them. A 4xx is permanent -- a
        bad token or entity fails every attempt identically -- so it is
        reported loudly and returns without retrying.
        """
        if not self.ha_url or not self.ha_token:
            print("HA_URL and HA_TOKEN not configured; relying on HA Template Cover or Automation to trigger button.")
            return

        def press() -> None:
            api_url = f"{self.ha_url}/api/services/button/press"
            headers = {
                "Authorization": f"Bearer {self.ha_token}",
                "Content-Type": "application/json",
            }
            data = {"entity_id": self.trigger_button}

            print(f"Pressing button {self.trigger_button} via Home Assistant API...")
            try:
                resp = requests.post(api_url, headers=headers, json=data, timeout=5)
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as err:
                # Transient: the endpoint may answer on the next attempt.
                raise RuntimeError(f"HA button press failed: {err}") from err
            if resp.status_code >= 500:
                # Transient: the peer may be restarting or overloaded.
                raise RuntimeError(f"HA button press got HTTP {resp.status_code}: {resp.text}")
            if resp.status_code == 200:
                print("Button pressed successfully.")
                return
            # Anything else short of 500 (4xx in particular) is permanent:
            # retrying cannot fix a bad token or a wrong entity. Report
            # loudly and do not retry.
            print(
                f"HA button press got HTTP {resp.status_code}: {resp.text} "
                "(permanent failure; not retrying)",
                file=sys.stderr,
            )

        retry_call(press, retry_on=lambda e: isinstance(e, RuntimeError))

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

    def _track_frame(self, res: dict):
        """Advance the door state machine by one detection result.

        ``valid`` comes from the detector's own plausibility gate, never from
        whether the estimator returned a number: PositionEstimator holds its
        window median indefinitely by design, so a permanently blind camera
        must arrive here as a miss or _handle_miss can never fire.
        """
        self._refresh_calibration()

        valid = bool(res.get("valid", False))

        # One atomic read-and-clear: a command submitted by the MQTT thread
        # after this drain is kept for the next frame, never overwritten.
        command = self._command_mailbox.drain()
        door_state = self._state_machine.update(
            Observation(
                valid=valid,
                position_pct=self._estimator.push(res["open_percent"]),
                camera_ok=True,
                now=time.monotonic(),
            ),
            command,
        )
        # Once a missing tag confirms OPEN, clear stale pre-open positions so
        # they cannot bias the median when the door later re-enters view.
        if door_state.reason == "tag_missing_open":
            self._estimator.reset()

        # Evidence is established as soon as we see a valid tag OR the state
        # machine reaches a mapped state from working camera frames (e.g. cold
        # start with the door already open).
        self._seen_valid = self._seen_valid or valid or (door_state.ha_state is not None)
        if door_state.position_pct is not None:
            self.current_pct = door_state.position_pct
        return door_state

    def _resolve_publish(self, door_state):
        """Map a DoorState onto the values that actually go on the wire.

        The status_disabled override is applied last, after the state machine,
        so a disabled door reports closed at 0% whatever the machine decided.
        """
        ha_state = door_state.ha_state or UNMAPPED_STATE
        # Keep the vocabulary the dashboard and HA automations already expect:
        # the machine's "still" and "stalled" both mean nothing is moving.
        motion = (
            "stationary"
            if door_state.motion in ("still", "stalled")
            else door_state.motion
        )
        # The machine reports its last valid position; None means nothing has
        # ever been confirmed under the current machine (including right after
        # a recalibration swapped it in), so STATE and POSITION stay unpublished
        # rather than reporting a fabricated 0% or a stale pre-recalibration
        # position. The poll loop holds both topics back while pct is None.
        pct = door_state.position_pct

        if GLOBAL_STATE.status_disabled:
            ha_state = "closed"
            pct = 0
            motion = "disabled"
        return ha_state, pct, motion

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
                    # A gap invalidates the median window: positions measured
                    # before it are not comparable to positions after it.
                    self._estimator.reset()
                    self._note_snapshot_failure(t_now)
                    # Camera health reaches the state machine: this miss
                    # observation feeds the miss ladder and the rolling
                    # health window, which never saw a dead camera while this
                    # path continued before _track_frame. The two mechanisms
                    # are independent and both run here: the
                    # SNAPSHOT_FAILURE_LIMIT counter above still owns
                    # DOOR_AVAILABILITY_TOPIC (counter-driven, not
                    # ladder-driven), and the ladder only gates per-frame
                    # state. The mailbox is deliberately NOT drained on this
                    # frame: a command issued during the outage is held,
                    # not consumed, and applies on the first recovered frame.
                    self._state_machine.update(
                        Observation(valid=False, camera_ok=False, position_pct=None,
                                    now=time.monotonic()),
                        None,
                    )
                    time.sleep(IDLE_INTERVAL)
                    continue
                self._note_snapshot_success()

                try:
                    res = detect_garage_status(
                        image_input=img_path,
                        annotate=self.publish_camera or self.enable_web,
                        output_annotated_path=temp_annotated if (self.publish_camera or self.enable_web) else None,
                    )
                except Exception as err:
                    # check_plausibility reads five calibration keys per frame and
                    # this loop has no generic handler, so a hand-edited value of
                    # the wrong type would otherwise end tracking for good.
                    print(f"[{t_now}] Detection error: {err}", file=sys.stderr)
                    self._estimator.reset()
                    time.sleep(IDLE_INTERVAL)
                    continue
                conf = res["confidence"] * 100
                inf_ms = res["inference_ms"]

                door_state = self._track_frame(res)
                ha_state, pct, motion = self._resolve_publish(door_state)
                self.current_state = ha_state

                if door_state.confirmed and door_state.state in ("CLOSED", "OPEN"):
                    # Terminal confirmed: the door has settled, go back to IDLE.
                    self.fast_polling_until = 0.0
                    self.fast_polling_source = "none"

                # Check if in fast MOVING mode (due to motion, or recently pressed button)
                is_fast_mode = (
                    (time.time() < self.fast_polling_until)
                    or (motion != "stationary")
                )
                sleep_time = MOVING_INTERVAL if is_fast_mode else IDLE_INTERVAL
                mode_str = f"MOVING ({sleep_time:.1f}s)" if is_fast_mode else f"IDLE ({sleep_time:.1f}s)"

                # Publish states to MQTT. Held back until the first valid
                # detection so a cold start cannot tell Home Assistant the door
                # is closed at 0% on no evidence at all, and while the machine
                # has no confirmed position (e.g. right after a recalibration
                # swapped in a fresh one) so no stale pre-ruler position leaks.
                # Availability answers "has this bridge ever seen a valid
                # frame", so it keys on evidence rather than on whether the state
                # machine has mapped the door to an endpoint. Mid-travel has no
                # mapped state for the entire journey, and the cover must not go
                # unavailable while the door moves.
                #
                # _seen_valid is monotonic, so it answers "has this bridge ever
                # seen a valid frame", not "can it tell you anything right now".
                # It is deliberately not the camera-health signal: a camera that
                # dies mid-run leaves the last retained "online" standing while
                # the cover keeps reporting a stale position. That job belongs to
                # the consecutive-snapshot-failure counter (see
                # _note_snapshot_failure), which flips this topic offline on the
                # SNAPSHOT_FAILURE_LIMIT'th failure and back on the first success.
                # The state machine's miss ladder cannot carry it: the ladder
                # does see a dead camera now (the failure path feeds it a miss
                # observation), but it fires on every miss -- camera failure or
                # detection miss alike -- so it does not count consecutive
                # snapshot failures the way this topic needs. The LWT covers
                # process death only.
                has_evidence = self._has_evidence()

                # POSITION gates on the position alone. Gating it on endpoint
                # confirmation would darken the sensor exactly while the door
                # moves, which is when it matters.
                publish_position = has_evidence and pct is not None
                if publish_position:
                    self.client.publish(
                        POSITION_TOPIC, payload=str(pct), qos=0, retain=True
                    )

                # STATE additionally requires a mapped state, so the undeclared
                # UNMAPPED_STATE is withheld instead of published.
                publish_state = has_evidence and pct is not None and ha_state != UNMAPPED_STATE
                if publish_state:
                    self.client.publish(STATE_TOPIC, payload=ha_state, qos=0, retain=True)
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
                    "valid": res.get("valid", False),
                    "stale": door_state.stale,
                    "degraded": door_state.degraded,
                    "status": res.get("status"),
                    # Why the detector rejected this frame. Without it an operator
                    # seeing valid=false cannot tell "marker not found" from
                    # implausible_size from out_of_travel.
                    "rejection_reason": res.get("rejection_reason"),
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

                # Door-scoped availability: offline only when there is no
                # evidence at all, so the cover can go unavailable
                # independently of the bridge-wide AVAILABILITY_TOPIC.
                self.client.publish(
                    DOOR_AVAILABILITY_TOPIC,
                    payload="online" if has_evidence else "offline",
                    qos=1,
                    retain=True,
                )

                # Diagnostics health payload. The six DoorState health fields
                # plus the detector's rejection reason, which is the only way to
                # tell one rejection from another. door_state drives value_template
                # as the state.
                diagnostics = {
                    "door_state": door_state.state,
                    "stale": door_state.stale,
                    "degraded": door_state.degraded,
                    "fault": door_state.fault,
                    "detection_rate": door_state.detection_rate,
                    "last_confirmed_at": door_state.last_confirmed_at,
                    "rejection_reason": res.get("rejection_reason"),
                }
                self.client.publish(
                    DIAGNOSTICS_TOPIC, json.dumps(diagnostics), qos=0, retain=True
                )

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
                    dashboard_res = dict(res)
                    if door_state.ha_state is not None:
                        dashboard_res["status"] = door_state.state
                        dashboard_res["open_percent"] = pct
                        dashboard_res["is_closed"] = door_state.state == "CLOSED"
                        dashboard_res["is_open"] = door_state.state == "OPEN"
                    GLOBAL_STATE.update(
                        dashboard_res,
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
                filled = int(bar_len * ((pct if pct is not None else 0) / 100.0))
                bar = "#" * filled + "-" * (bar_len - filled)
                pos_label = "?" if pct is None else f"{pct}"
                print(
                    f"[{t_now}] HA State: {ha_state:<8} | Pos: {pos_label:>3}% [{bar}] | Motion: {motion:<10} | Mode: {mode_str:<13} | Conf: {conf:.0f}% | Inf: {inf_ms:.1f}ms",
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
            with contextlib.suppress(Exception):
                self.web_server.shutdown()
        # Best-effort: let queued off-thread work finish, but never let a
        # shutdown hiccup keep the bridge from reporting stopped.
        with contextlib.suppress(Exception):
            self._task_runner.shutdown()
        with contextlib.suppress(Exception):
            self.client.publish(AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True)
            # Clean-shutdown counterpart to the cover's LWT: a Ctrl-C must take
            # the cover offline too, not just the bridge-wide entities.
            self.client.publish(
                DOOR_AVAILABILITY_TOPIC, payload="offline", qos=1, retain=True
            )
            self.client.loop_stop()
            self.client.disconnect()
        print("Home Assistant MQTT bridge stopped.")
