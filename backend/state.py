"""Shared live telemetry state for the garage camera tracker.

Deliberately free of web-framework imports: the MQTT bridge needs this state
without loading FastAPI/uvicorn, so the dashboard can stay switched off.
"""
import asyncio
import json
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

import cv2
import numpy as np

from backend.mqtt.config import IDLE_INTERVAL, MOVING_INTERVAL, SCRYPTED_MOTION_DEVICE_IDS
from backend.vision.detector import load_calibration


def generate_standby_frame() -> bytes:
    """Generate a clean 16:9 dark neutral standby frame with reticle for initial state or gaps."""
    img = np.zeros((720, 1280, 3), dtype=np.uint8)
    img[:] = (12, 12, 14)  # dark zinc #0c0c0e
    # Grid lines
    for x in range(0, 1280, 80):
        cv2.line(img, (x, 0), (x, 720), (28, 28, 34), 1)
    for y in range(0, 720, 80):
        cv2.line(img, (0, y), (1280, y), (28, 28, 34), 1)
    # Center reticle
    cv2.drawMarker(img, (640, 360), (60, 60, 70), cv2.MARKER_CROSS, 32, 1)
    cv2.circle(img, (640, 360), 40, (40, 40, 48), 1)
    cv2.putText(
        img,
        "GARAGE VISION // STANDBY - AWAITING CAMERA FEED",
        (350, 365),
        cv2.FONT_HERSHEY_SIMPLEX,
        0.55,
        (140, 140, 150),
        1,
        cv2.LINE_AA,
    )
    ret, jpeg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return jpeg.tobytes() if ret else b""


class DashboardState:
    """Thread-safe state container for real-time telemetry and camera frames."""

    def __init__(self):
        self.lock = threading.Lock()
        calib = load_calibration()
        self.status_disabled = bool(calib.get("status_disabled", False))
        # Deadbands from calibration, used to derive is_closed/is_open when a
        # detection does not carry them (same defaults as detector.py).
        self.closed_deadband_percent = calib.get("closed_deadband_percent", 3)
        self.open_deadband_percent = calib.get("open_deadband_percent", 95)
        self.status = "DISABLED" if self.status_disabled else "CLOSED"
        self.open_percent = 0
        self.is_closed = True
        self.is_open = False
        self.confidence = 94.0
        self.inference_ms = 22.0
        self.tag_detected = True
        self.y_pos = 796
        self.y_closed = 796
        self.y_open = 240
        self.tag_panel = "middle"
        self.motion = "disabled" if self.status_disabled else "stationary"
        self.last_updated = datetime.now().isoformat()
        self.latest_frame_jpeg: Optional[bytes] = None
        self.frame_id = 0
        self.lowlight = False
        # Per-Scrypted-camera motion tracking (single source of truth: ha_mqtt.config.SCRYPTED_MOTION_DEVICE_IDS)
        self._scrypted_motion_devices: Dict[int, bool] = {did: False for did in SCRYPTED_MOTION_DEVICE_IDS}
        self._last_motion_device: Optional[int] = None
        self.events: List[Dict[str, Any]] = [
            {
                "time": datetime.now().strftime("%H:%M:%S"),
                "type": "system",
                "message": "Vision tracker telemetry initialized",
                "status": "CLOSED",
            }
        ]
        self.ha_configured = False
        self.fast_polling_until = 0.0
        self.wake_event = threading.Event()
        self.poll_interval_idle = IDLE_INTERVAL
        self.poll_interval_moving = MOVING_INTERVAL
        self.current_poll_interval = self.poll_interval_idle
        self.polling_mode = "idle"
        self.on_trigger_callbacks: List[Any] = []
        self.ws_clients: List[Any] = []  # live dashboard websockets (only present when the dashboard runs)
        self.ws_lock = threading.Lock()
        self.loop: Optional[asyncio.AbstractEventLoop] = None

    def _is_fast(self, now: float) -> bool:
        """Determines whether polling should run at fast (moving) interval."""
        if self.polling_mode == "moving":
            return True
        return (now < self.fast_polling_until) or (self.motion != "stationary")

    def register_trigger_callback(self, cb):
        self.on_trigger_callbacks.append(cb)

    def add_ws_client(self, ws: Any):
        with self.ws_lock:
            if ws not in self.ws_clients:
                self.ws_clients.append(ws)

    def remove_ws_client(self, ws: Any):
        with self.ws_lock:
            if ws in self.ws_clients:
                self.ws_clients.remove(ws)

    def broadcast_ws(self, data: Optional[Dict[str, Any]] = None):
        if data is None:
            data = self.get_status_dict()
        payload = json.dumps(data)
        with self.ws_lock:
            if not self.ws_clients or not self.loop:
                return
            dead = []
            for ws in self.ws_clients:
                try:
                    asyncio.run_coroutine_threadsafe(ws.send_text(payload), self.loop)
                except Exception:
                    dead.append(ws)
            for d in dead:
                if d in self.ws_clients:
                    self.ws_clients.remove(d)

    def trigger_fast_polling(self, duration: float = 30.0, source: str = "button"):
        with self.lock:
            self.fast_polling_until = max(self.fast_polling_until, time.time() + duration)
            self.current_poll_interval = self.poll_interval_moving
            self.polling_mode = "moving"
            event_type = "motion" if source == "motion" else "trigger"
            device_info = f" from camera {self._last_motion_device}" if source == "motion" and self._last_motion_device else ""
            event_msg = (
                f"Motion detected via camera{device_info} - Switched to FAST polling ({duration:.0f}s)"
                if source == "motion"
                else f"Door button triggered - Switched to FAST polling ({duration:.0f}s)"
            )
            self.events.insert(
                0,
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "type": event_type,
                    "message": event_msg,
                    "status": self.status,
                },
            )
            self.events = self.events[:50]
        self.wake_event.set()
        for cb in self.on_trigger_callbacks:
            try:
                cb(duration)
            except TypeError:
                try:
                    cb()
                except Exception:
                    pass
            except Exception:
                pass
        self.broadcast_ws()

    def set_status_disabled(self, disabled: bool):
        with self.lock:
            self.status_disabled = bool(disabled)
            msg = (
                "Door status tracking DISABLED (dawn/maintenance override)"
                if self.status_disabled
                else "Door status tracking RE-ENABLED"
            )
            self.events.insert(
                0,
                {
                    "time": datetime.now().strftime("%H:%M:%S"),
                    "type": "override",
                    "message": msg,
                    "status": "DISABLED" if self.status_disabled else self.status,
                },
            )
            self.events = self.events[:50]
            if self.status_disabled:
                self.status = "DISABLED"
                self.open_percent = 0
                self.is_closed = True
                self.is_open = False
                self.motion = "disabled"
            else:
                self.motion = "stationary"
        self.broadcast_ws()

    def update(
        self,
        detection: Dict[str, Any],
        motion: str = "stationary",
        jpeg_bytes: Optional[bytes] = None,
        poll_interval: Optional[float] = None,
        polling_mode: Optional[str] = None,
        scrypted_motion_devices: Optional[Dict[int, bool]] = None,
        last_motion_device: Optional[int] = None,
    ):
        with self.lock:
            prev_status = self.status
            prev_pct = self.open_percent

            if self.status_disabled:
                self.status = "DISABLED"
                self.open_percent = 0
                self.is_closed = True
                self.is_open = False
                self.motion = "disabled"
            else:
                if motion in ["opening", "closing"]:
                    self.status = motion.upper()
                else:
                    self.status = detection.get("status", self.status)
                detected_pct = detection.get("open_percent")
                if detected_pct is not None:
                    self.open_percent = int(detected_pct)
                # else: invalid detection — hold the last seen position.
                # status "UNKNOWN" (passed through above) marks the held
                # value as stale; the system never invents a position.
                self.is_closed = bool(detection.get("is_closed", self.open_percent <= self.closed_deadband_percent))
                self.is_open = bool(detection.get("is_open", self.open_percent >= self.open_deadband_percent))
                self.motion = motion

            if poll_interval is not None:
                self.current_poll_interval = float(poll_interval)
            else:
                now_ts = time.time()
                is_fast = self._is_fast(now_ts)
                self.current_poll_interval = self.poll_interval_moving if is_fast else self.poll_interval_idle

            if polling_mode is not None:
                self.polling_mode = polling_mode
                if polling_mode == "idle":
                    self.fast_polling_until = 0.0
            else:
                now_ts = time.time()
                is_fast = self._is_fast(now_ts)
                self.polling_mode = "moving" if is_fast else "idle"

            self.confidence = (
                float(detection.get("confidence", 0.0)) * 100.0
                if detection.get("confidence", 0.0) <= 1.0
                else float(detection.get("confidence", 0.0))
            )
            self.inference_ms = float(detection.get("inference_ms", 0.0))
            self.tag_detected = bool(detection.get("tag_detected", False))
            self.y_pos = detection.get("y_pos")
            self.y_closed = detection.get("y_closed", self.y_closed)
            self.y_open = detection.get("y_open", self.y_open)
            self.tag_panel = detection.get("tag_panel", self.tag_panel)
            self.last_updated = datetime.now().isoformat()
            self.frame_id += 1
            self.lowlight = bool(detection.get("lowlight", False))

            # Update Scrypted motion device tracking
            if scrypted_motion_devices:
                self._scrypted_motion_devices = scrypted_motion_devices
            if last_motion_device is not None:
                self._last_motion_device = last_motion_device

            if jpeg_bytes:
                self.latest_frame_jpeg = jpeg_bytes

            # Log significant status changes
            if prev_status != self.status or abs(prev_pct - self.open_percent) >= 15:
                event_type = "status_change" if prev_status != self.status else "motion"
                msg = (
                    f"Door status changed to {self.status} ({self.open_percent}%)"
                    if prev_status != self.status
                    else f"Door moved to {self.open_percent}%"
                )
                self.events.insert(
                    0,
                    {
                        "time": datetime.now().strftime("%H:%M:%S"),
                        "type": event_type,
                        "message": msg,
                        "status": self.status,
                    },
                )
                self.events = self.events[:50]

        self.broadcast_ws()

    def get_status_dict(self) -> Dict[str, Any]:
        with self.lock:
            now_ts = time.time()
            is_fast = self._is_fast(now_ts)
            rem = max(0, int(self.fast_polling_until - now_ts))
            current_interval = self.current_poll_interval if self.current_poll_interval else (self.poll_interval_moving if is_fast else self.poll_interval_idle)
            mode = self.polling_mode if self.polling_mode else ("moving" if is_fast else "idle")
            return {
                "status": "DISABLED" if self.status_disabled else self.status,
                "status_disabled": self.status_disabled,
                "open_percent": self.open_percent,
                "is_closed": self.is_closed,
                "is_open": self.is_open,
                "confidence": round(self.confidence, 1),
                "inference_ms": round(self.inference_ms, 1),
                "tag_detected": self.tag_detected,
                "y_pos": self.y_pos,
                "y_closed": self.y_closed,
                "y_open": self.y_open,
                "tag_panel": self.tag_panel,
                "motion": self.motion,
                "is_fast_mode": is_fast,
                "fast_remaining_sec": rem,
                "poll_interval_idle": round(self.poll_interval_idle, 2),
                "poll_interval_moving": round(self.poll_interval_moving, 2),
                "current_poll_interval": round(current_interval, 2),
                "polling_mode": mode,
                "last_updated": self.last_updated,
                "frame_id": self.frame_id,
                "events": self.events[:20],
                "ha_configured": self.ha_configured,
                "lowlight": self.lowlight,
                # Per-Scrypted-camera motion tracking
                "scrypted_motion_devices": getattr(self, "_scrypted_motion_devices", {}),
                "last_motion_device": getattr(self, "_last_motion_device", None),
            }

    def get_latest_jpeg(self) -> Optional[bytes]:
        with self.lock:
            return self.latest_frame_jpeg


GLOBAL_STATE = DashboardState()
