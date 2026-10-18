#!/usr/bin/env python3
"""
Garage Camera Vision - FastAPI Backend & Real-Time Telemetry Server

Serves the compiled Vite + React SPA static bundle, provides real-time WebSocket telemetry,
exposes live camera snapshot streaming, and handles garage actuator trigger requests.
"""

import argparse
import asyncio
from contextlib import asynccontextmanager
import json
import os
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from detector import (
    ARUCO_TARGET_ID,
    _ARUCO_DETECTOR,
    DetectionSmoother,
    detect_garage_status,
    load_calibration,
    save_calibration,
)
from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot

DEFAULT_PORT = int(os.environ.get("WEB_PORT", "8080"))
DEFAULT_HOST = os.environ.get("WEB_HOST", "0.0.0.0")

GLOBAL_LOOP: Optional[asyncio.AbstractEventLoop] = None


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
        # Per-Scrypted-camera motion tracking
        import os
        _raw_ids = os.environ.get("SCRYPTED_MOTION_DEVICE_IDS", "34")
        self._scrypted_motion_devices: Dict[int, bool] = {
            int(x.strip()): False for x in _raw_ids.split(",") if x.strip()
        }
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
        self.poll_interval_idle = float(os.environ.get("POLL_INTERVAL_IDLE", "3.0"))
        self.poll_interval_moving = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))
        self.current_poll_interval = self.poll_interval_idle
        self.polling_mode = "idle"
        self.on_trigger_callbacks: List[Any] = []
        self.ws_clients: List[WebSocket] = []
        self.ws_lock = threading.Lock()

    def register_trigger_callback(self, cb):
        self.on_trigger_callbacks.append(cb)

    def add_ws_client(self, ws: WebSocket):
        with self.ws_lock:
            if ws not in self.ws_clients:
                self.ws_clients.append(ws)

    def remove_ws_client(self, ws: WebSocket):
        with self.ws_lock:
            if ws in self.ws_clients:
                self.ws_clients.remove(ws)

    def broadcast_ws(self, data: Optional[Dict[str, Any]] = None):
        if data is None:
            data = self.get_status_dict()
        payload = json.dumps(data)
        with self.ws_lock:
            if not self.ws_clients or not GLOBAL_LOOP:
                return
            dead = []
            for ws in self.ws_clients:
                try:
                    asyncio.run_coroutine_threadsafe(ws.send_text(payload), GLOBAL_LOOP)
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
                self.open_percent = int(detection.get("open_percent", self.open_percent))
                self.is_closed = bool(detection.get("is_closed", self.open_percent <= 3))
                self.is_open = bool(detection.get("is_open", self.open_percent >= 95))
                self.motion = motion

            if poll_interval is not None:
                self.current_poll_interval = float(poll_interval)
            else:
                now_ts = time.time()
                is_fast = (now_ts < self.fast_polling_until) or (self.motion != "stationary")
                self.current_poll_interval = self.poll_interval_moving if is_fast else self.poll_interval_idle

            if polling_mode is not None:
                self.polling_mode = polling_mode
                if polling_mode == "idle":
                    self.fast_polling_until = 0.0
            else:
                now_ts = time.time()
                is_fast = (now_ts < self.fast_polling_until) or (self.motion != "stationary")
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
            is_fast = (self.polling_mode == "moving") or (now_ts < self.fast_polling_until) or (self.motion != "stationary")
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
_SMOOTHER = DetectionSmoother(miss_threshold=4)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global GLOBAL_LOOP
    GLOBAL_LOOP = asyncio.get_running_loop()
    yield


app = FastAPI(title="Garage Vision Live Telemetry API", lifespan=lifespan)


@app.get("/api/status")
def get_status():
    """Returns current door detection telemetry, motion state, and event log."""
    return JSONResponse(
        content=GLOBAL_STATE.get_status_dict(),
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.get("/api/snapshot")
@app.get("/api/live.jpg")
def get_snapshot():
    """Streams the latest annotated camera snapshot JPEG."""
    jpeg_bytes = GLOBAL_STATE.get_latest_jpeg()
    if not jpeg_bytes:
        for candidate in [
            Path("snapshots/ha_latest_annotated.jpg"),
            Path("snapshots/ha_live.jpg"),
            Path("snapshots/live_tracking_annotated.jpg"),
            Path("snapshots/snapshot_20261004_141957.jpg"),
        ]:
            if candidate.exists():
                try:
                    jpeg_bytes = candidate.read_bytes()
                    break
                except Exception:
                    pass

    if not jpeg_bytes:
        jpeg_bytes = generate_standby_frame()

    return Response(
        content=jpeg_bytes,
        media_type="image/jpeg",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"},
    )


@app.post("/api/scan")
def scan_endpoint():
    """Forces an immediate camera snapshot capture and detection run."""
    try:
        img_path = take_snapshot(output_dir="snapshots", custom_filename="ha_live.jpg", timeout=5)
        res = _SMOOTHER.run(
            img_path,
            annotate=True,
            output_annotated_path="snapshots/ha_latest_annotated.jpg",
        )
        annotated_file = Path("snapshots/ha_latest_annotated.jpg")
        img_bytes = annotated_file.read_bytes() if annotated_file.exists() else None
        GLOBAL_STATE.update(res, motion="manual_scan", jpeg_bytes=img_bytes)
        return {"success": True, "result": res}
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/trigger")
def trigger_endpoint():
    """Triggers garage door actuator and switches to fast polling mode."""
    fast_duration = float(os.environ.get("TRIGGER_FAST_POLL_DURATION", "30.0"))
    GLOBAL_STATE.trigger_fast_polling(duration=fast_duration)

    ha_url = os.environ.get("HA_URL", "")
    ha_token = os.environ.get("HA_TOKEN", "")
    ha_button = os.environ.get("HA_TRIGGER_BUTTON", "button.garage_smart_garage_garage_door_trigger")

    if ha_url and ha_token:
        try:
            import requests

            requests.post(
                f"{ha_url.rstrip('/')}/api/services/button/press",
                headers={"Authorization": f"Bearer {ha_token}", "Content-Type": "application/json"},
                json={"entity_id": ha_button},
                timeout=5,
            )
            return {
                "success": True,
                "message": f"Button {ha_button} pressed via HA API. Fast tracking enabled for {fast_duration:.0f}s.",
            }
        except Exception as e:
            return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

    return {
        "success": True,
        "message": f"Trigger received! Fast vision tracking enabled for {fast_duration:.0f}s.",
    }


@app.post("/api/status/toggle")
async def toggle_status_endpoint(request: Request):
    """Toggles or sets door status tracking disabled state (e.g. for dawn-time false triggers)."""
    try:
        body = await request.json() if request.headers.get("content-type") == "application/json" else {}
    except Exception:
        body = {}
    new_val = body.get("disabled")
    if new_val is None:
        new_val = not GLOBAL_STATE.status_disabled
    GLOBAL_STATE.set_status_disabled(bool(new_val))
    save_calibration({"status_disabled": bool(new_val)})
    return {
        "success": True,
        "status_disabled": GLOBAL_STATE.status_disabled,
        "status": GLOBAL_STATE.get_status_dict(),
    }


@app.post("/api/status/disable")
def disable_status_endpoint():
    """Disables door status tracking (e.g. at dawn or for maintenance)."""
    GLOBAL_STATE.set_status_disabled(True)
    save_calibration({"status_disabled": True})
    return {"success": True, "status_disabled": True, "status": GLOBAL_STATE.get_status_dict()}


@app.post("/api/status/enable")
def enable_status_endpoint():
    """Re-enables normal door status tracking."""
    GLOBAL_STATE.set_status_disabled(False)
    save_calibration({"status_disabled": False})
    return {"success": True, "status_disabled": False, "status": GLOBAL_STATE.get_status_dict()}


@app.get("/api/calibration")
def get_calibration_endpoint():
    """Returns stored calibration settings and current live marker detection."""
    calib = load_calibration()
    live_marker = None
    try:
        sample_path = Path("snapshots/ha_live.jpg")
        if sample_path.exists():
            img = cv2.imread(str(sample_path))
            if img is not None and _ARUCO_DETECTOR is not None:
                gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
                corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)
                if ids is not None and len(ids) > 0:
                    for idx, mid in enumerate(ids.flatten()):
                        if mid == ARUCO_TARGET_ID:
                            c = corners[idx][0]
                            live_marker = {
                                "id": int(mid),
                                "center_x": int(round(float(np.mean(c[:, 0])))),
                                "center_y": int(round(float(np.mean(c[:, 1])))),
                                "width": int(round(float(np.max(c[:, 0]) - np.min(c[:, 0])))),
                                "height": int(round(float(np.max(c[:, 1]) - np.min(c[:, 1])))),
                            }
                            break
    except Exception:
        pass

    return {
        "success": True,
        "calibration": calib,
        "live_marker": live_marker,
        "current_y": GLOBAL_STATE.y_pos,
    }


@app.post("/api/calibration")
async def update_calibration_endpoint(request: Request):
    """Updates calibration settings in calibration.json."""
    try:
        body = await request.json()
        new_calib = save_calibration(body)
        return {"success": True, "calibration": new_calib}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})


@app.post("/api/calibration/capture-closed")
def capture_closed_endpoint():
    """Captures a live snapshot, detects ArUco marker, and sets CLOSED position & corridor."""
    try:
        img_path = take_snapshot(output_dir="snapshots", custom_filename="ha_live.jpg", timeout=5)
        img = cv2.imread(str(img_path))
        if img is None or _ARUCO_DETECTOR is None:
            return JSONResponse(status_code=500, content={"success": False, "error": "Camera frame read error"})

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)
        if ids is None or len(ids) == 0:
            return JSONResponse(status_code=400, content={"success": False, "error": "No ArUco marker ID 0 found in frame!"})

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

        # Trigger re-scan with new calibration
        res = _SMOOTHER.run(img_path, annotate=True, output_annotated_path="snapshots/ha_latest_annotated.jpg")
        annotated_file = Path("snapshots/ha_latest_annotated.jpg")
        img_bytes = annotated_file.read_bytes() if annotated_file.exists() else None
        GLOBAL_STATE.update(res, motion="calibrated_closed", jpeg_bytes=img_bytes)

        return {"success": True, "calibration": new_calib, "result": res}
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.post("/api/calibration/capture-open")
def capture_open_endpoint():
    """Captures a live snapshot and sets OPEN limit."""
    try:
        img_path = take_snapshot(output_dir="snapshots", custom_filename="ha_live.jpg", timeout=5)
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

        res = _SMOOTHER.run(img_path, annotate=True, output_annotated_path="snapshots/ha_latest_annotated.jpg")
        annotated_file = Path("snapshots/ha_latest_annotated.jpg")
        img_bytes = annotated_file.read_bytes() if annotated_file.exists() else None
        GLOBAL_STATE.update(res, motion="calibrated_open", jpeg_bytes=img_bytes)

        return {"success": True, "calibration": new_calib, "result": res}
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})


@app.get("/api/tag/printable.pdf")
def get_printable_pdf():
    """Directly download the maximum printable US Letter PDF."""
    pdf_path = Path(__file__).resolve().parent / "templates" / "aruco_marker_letter.pdf"
    if not pdf_path.exists():
        return JSONResponse(status_code=404, content={"error": "Printable PDF not generated"})
    return FileResponse(
        str(pdf_path),
        media_type="application/pdf",
        filename="aruco_marker_letter.pdf",
    )


@app.get("/api/tag/printable.png")
def get_printable_png():
    """Directly download the 300 DPI printable US Letter PNG."""
    png_path = Path(__file__).resolve().parent / "templates" / "aruco_marker_letter.png"
    if not png_path.exists():
        return JSONResponse(status_code=404, content={"error": "Printable PNG not generated"})
    return FileResponse(
        str(png_path),
        media_type="image/png",
        filename="aruco_marker_letter.png",
    )


@app.websocket("/api/ws")
async def websocket_endpoint(websocket: WebSocket):
    """Real-time WebSocket telemetry stream."""
    await websocket.accept()
    GLOBAL_STATE.add_ws_client(websocket)
    try:
        await websocket.send_text(json.dumps(GLOBAL_STATE.get_status_dict()))
        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        GLOBAL_STATE.remove_ws_client(websocket)


# Mount static files compiled by Vite into frontend/dist
DIST_DIR = Path(__file__).resolve().parent / "frontend" / "dist"
if DIST_DIR.exists():
    app.mount("/", StaticFiles(directory=str(DIST_DIR), html=True), name="static")


def run_standalone_updater(webhook_url: str = DEFAULT_WEBHOOK_URL, poll_interval: float = 2.0):
    """Background loop that captures frames and updates GLOBAL_STATE when running standalone."""
    print(f"[Dashboard Background Updater] Starting loop with camera {webhook_url}...", flush=True)
    temp_annotated = Path("snapshots/ha_latest_annotated.jpg")
    last_pct = None

    idle_interval = float(os.environ.get("POLL_INTERVAL_IDLE", str(poll_interval)))
    moving_interval = float(os.environ.get("POLL_INTERVAL_MOVING", "0.8"))
    GLOBAL_STATE.poll_interval_idle = idle_interval
    GLOBAL_STATE.poll_interval_moving = moving_interval

    while True:
        try:
            img_path = take_snapshot(
                base_url=webhook_url,
                output_dir="snapshots",
                custom_filename="ha_live.jpg",
                timeout=5,
            )
            res = _SMOOTHER.run(
                img_path,
                annotate=True,
                output_annotated_path=temp_annotated,
            )
            pct = res["open_percent"]
            motion = "stationary"
            if last_pct is not None:
                if pct > last_pct + 1:
                    motion = "opening"
                elif pct < last_pct - 1:
                    motion = "closing"
            last_pct = pct

            is_fast = (time.time() < GLOBAL_STATE.fast_polling_until) or (motion != "stationary")
            sleep_time = moving_interval if is_fast else idle_interval

            img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
            GLOBAL_STATE.update(
                res,
                motion=motion,
                jpeg_bytes=img_bytes,
                poll_interval=sleep_time,
                polling_mode="moving" if is_fast else "idle",
            )
        except Exception:
            _SMOOTHER.reset()
            sample = Path("snapshots/snapshot_20261004_141957.jpg")
            if sample.exists():
                try:
                    res = detect_garage_status(sample, annotate=True, output_annotated_path=temp_annotated)
                    img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
                    GLOBAL_STATE.update(res, motion="stationary", jpeg_bytes=img_bytes, poll_interval=idle_interval, polling_mode="idle")
                except Exception:
                    pass

        is_fast = (time.time() < GLOBAL_STATE.fast_polling_until) or (last_pct is not None and motion != "stationary")
        sleep_time = moving_interval if is_fast else idle_interval
        GLOBAL_STATE.wake_event.wait(timeout=sleep_time)
        GLOBAL_STATE.wake_event.clear()


class WebServerWrapper:
    """Wrapper around uvicorn.Server providing backward-compatible .shutdown() method."""

    def __init__(self, uvicorn_server: uvicorn.Server, thread: threading.Thread):
        self.server = uvicorn_server
        self.thread = thread

    def shutdown(self):
        self.server.should_exit = True
        self.thread.join(timeout=3)


def start_web_server(
    port: int = DEFAULT_PORT,
    host: str = DEFAULT_HOST,
    start_updater: bool = False,
    webhook_url: str = DEFAULT_WEBHOOK_URL,
) -> WebServerWrapper:
    """Starts FastAPI + Uvicorn server in a background thread."""
    config = uvicorn.Config(app=app, host=host, port=port, log_level="warning")
    server = uvicorn.Server(config)
    server_thread = threading.Thread(target=server.run, daemon=True)
    server_thread.start()

    print(f"\n=======================================================", flush=True)
    print(f"  GARAGE CAMERA VISION - FASTAPI REACT SPA LAUNCHED", flush=True)
    print(f"  URL: http://{host if host != '0.0.0.0' else 'localhost'}:{port}", flush=True)
    print(f"=======================================================\n", flush=True)

    if start_updater:
        updater_thread = threading.Thread(
            target=run_standalone_updater,
            args=(webhook_url,),
            daemon=True,
        )
        updater_thread.start()

    return WebServerWrapper(server, server_thread)


def main():
    parser = argparse.ArgumentParser(description="Run the Modern Garage Camera Web Dashboard.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default: {DEFAULT_PORT})")
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"HTTP host (default: {DEFAULT_HOST})")
    parser.add_argument("--url", default=DEFAULT_WEBHOOK_URL, help="Camera webhook URL")
    parser.add_argument("--no-updater", action="store_true", help="Do not run standalone camera polling loop")

    args = parser.parse_args()

    sample = Path("snapshots/snapshot_20261004_141957.jpg")
    if sample.exists():
        temp_annotated = Path("snapshots/ha_latest_annotated.jpg")
        res = detect_garage_status(sample, annotate=True, output_annotated_path=temp_annotated)
        img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
        GLOBAL_STATE.update(res, motion="stationary", jpeg_bytes=img_bytes)

    server_wrapper = start_web_server(
        port=args.port,
        host=args.host,
        start_updater=not args.no_updater,
        webhook_url=args.url,
    )

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\nStopping web dashboard...")
        server_wrapper.shutdown()


if __name__ == "__main__":
    main()
