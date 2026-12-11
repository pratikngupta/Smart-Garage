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
from pathlib import Path

import cv2
import uvicorn
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from backend.vision.detector import (
    detect_garage_status,
    find_aruco_marker,
    load_calibration,
    save_calibration,
)
from backend.mqtt.config import DEFAULT_WEB_HOST, DEFAULT_WEB_PORT, IDLE_INTERVAL, MOVING_INTERVAL, is_fast_mode
from backend.state import GLOBAL_STATE, generate_standby_frame
from backend.vision.snapshot import DEFAULT_WEBHOOK_URL, take_snapshot


@asynccontextmanager
async def lifespan(app: FastAPI):
    GLOBAL_STATE.loop = asyncio.get_running_loop()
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
        res = detect_garage_status(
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
            if img is not None:
                live_marker = find_aruco_marker(img)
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
        if img is None:
            return JSONResponse(status_code=500, content={"success": False, "error": "Camera frame read error"})

        marker = find_aruco_marker(img)
        if marker is None:
            return JSONResponse(status_code=400, content={"success": False, "error": "No ArUco marker ID 0 found in frame!"})

        h_img, w_img = img.shape[:2]
        cx = marker["center_x"]
        cy = marker["center_y"]
        tag_w = marker["width"]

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
            "marker_width_px": tag_w,
        }
        new_calib = save_calibration(updates)

        # Trigger re-scan with new calibration
        res = detect_garage_status(img_path, annotate=True, output_annotated_path="snapshots/ha_latest_annotated.jpg")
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
        if img is not None:
            marker = find_aruco_marker(img)
            if marker is not None:
                y_open = marker["center_y"]

        updates = {
            "y_open": y_open,
            "corridor_y_min_ratio": max(0.05, round(y_open / 1296.0 - 0.05, 3)),
            "door_frame_header": y_open,
        }
        new_calib = save_calibration(updates)

        res = detect_garage_status(img_path, annotate=True, output_annotated_path="snapshots/ha_latest_annotated.jpg")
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
DIST_DIR = Path(__file__).resolve().parents[2] / "frontend" / "dist"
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
            res = detect_garage_status(
                img_path,
                annotate=True,
                output_annotated_path=temp_annotated,
            )
            pct = res["open_percent"]
            motion = "stationary"
            if pct is None:
                # Invalid detection: hold the last known position instead of
                # comparing against a fabricated one. Staleness is carried by
                # res (valid=False, status="UNKNOWN") into GLOBAL_STATE.
                pct = last_pct
            if pct is not None and last_pct is not None:
                if pct > last_pct + 1:
                    motion = "opening"
                elif pct < last_pct - 1:
                    motion = "closing"
            last_pct = pct

            is_fast = is_fast_mode(time.time(), GLOBAL_STATE.fast_polling_until, motion, "moving" if motion != "stationary" else "idle")
            sleep_time = moving_interval if is_fast else idle_interval

            img_bytes = temp_annotated.read_bytes() if temp_annotated.exists() else None
            GLOBAL_STATE.update(
                res,
                motion=motion,
                jpeg_bytes=img_bytes,
                poll_interval=sleep_time,
                polling_mode="moving" if is_fast else "idle",
            )
        except Exception as e:
            print(f"[!] Error during web polling cycle: {e}", file=sys.stderr)

        is_fast = is_fast_mode(time.time(), GLOBAL_STATE.fast_polling_until, motion if motion != "stationary" else GLOBAL_STATE.motion, GLOBAL_STATE.polling_mode)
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
    port: int = DEFAULT_WEB_PORT,
    host: str = DEFAULT_WEB_HOST,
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
    parser.add_argument("--port", type=int, default=DEFAULT_WEB_PORT, help=f"HTTP port (default: {DEFAULT_WEB_PORT})")
    parser.add_argument("--host", default=DEFAULT_WEB_HOST, help=f"HTTP host (default: {DEFAULT_WEB_HOST})")
    parser.add_argument("--url", default=DEFAULT_WEBHOOK_URL, help="Camera webhook URL")
    parser.add_argument("--no-updater", action="store_true", help="Do not run standalone camera polling loop")

    args = parser.parse_args()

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
