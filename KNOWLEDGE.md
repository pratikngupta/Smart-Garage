# Smart Garage Camera Vision — Technical Reference

## Architecture Overview

The system replaces mechanical garage door sensors with a camera-based tracker. A printed
ArUco marker on the door panel gives the system a fixed reference point. OpenCV reads the
marker's position in each frame and converts it to a door elevation percentage (0–100%).

Data flows: camera → snapshot.py → detector.py → DashboardState (`backend/state.py`) → MQTT bridge
(+ web dashboard, only if enabled). Home Assistant auto-discovers entities via MQTT Discovery.

## Core Modules

### `backend/mqtt/` — Home Assistant Integration

This is the main production service. It runs in the background, polls the camera, and publishes
to Home Assistant over MQTT.

**MQTT entities created (auto-discovered, no YAML):**
- `cover.garage_door` — position slider, states: closed/open/opening/closing
- `sensor.garage_door_confidence` — detection confidence (%)
- `sensor.garage_door_inference_ms` — inference time (ms)
- `sensor.garage_door_polling_interval` — current poll frequency
- `binary_sensor.garage_camera_motion` — aggregate motion sensor
- `binary_sensor.garage_camera_motion_{id}` — per-camera motion sensors
- `camera.garage_door_status_camera` — live annotated feed
- `button.garage_camera_scan_now` — force immediate scan
- `button.garage_camera_calibrate_closed/open` — one-click calibration
- `switch.garage_camera_disable_status` — disable tracking

**Polling strategy:**
- `POLL_INTERVAL_IDLE` (default 3.0s) when the door is stationary
- `POLL_INTERVAL_MOVING` (default 0.8s) when the door is moving
- After a button trigger or motion event from Scrypted, fast polling engages for
  `TRIGGER_FAST_POLL_DURATION` (default 30s)
- The loop uses `threading.Event` (`wake_event`) so it can be interrupted instantly
  for scan commands

**Motion detection:**
- Subscribes to `/{id}/motionDetected` for each device in `SCRYPTED_MOTION_DEVICE_IDS`
- When any camera publishes `true`, the bridge triggers fast polling and publishes
  `"detected"` to `garage_camera/motion/detected`
- When all cameras report `false`, motion clears globally
- Motion is cleared globally only when every configured camera reports `false`
- Supports custom topic pattern via `SCRYPTED_MOTION_TOPIC_PATTERN` env var

### `backend/state.py` — Shared Telemetry State

`DashboardState` / `GLOBAL_STATE`: the single shared state object the bridge and the dashboard
both use. Thread-safe, no web-framework imports — so the tracker can run without FastAPI and
uvicorn ever being loaded.

### `backend/web/web_dashboard.py` — Web Server (optional)

FastAPI server, started only when `WEB_DASHBOARD_ENABLED` is true. Runs the React SPA, exposes
REST and WebSocket endpoints, and reads/writes `GLOBAL_STATE` from `backend/state.py`.

**Endpoints:**

| Endpoint | Method | Description |
|---|---|---|
| `/api/status` | GET | JSON telemetry: status, %, confidence, motion, events |
| `/api/snapshot` | GET | Latest annotated camera frame (JPEG) |
| `/api/scan` | POST | Force camera capture and detection |
| `/api/trigger` | POST | Trigger door actuator (engages fast polling) |
| `/api/status/toggle` | POST | Toggle status disabled override |
| `/api/status/disable` | POST | Disable tracking |
| `/api/status/enable` | POST | Enable tracking |
| `/api/calibration` | GET | Current calibration + live tag position |
| `/api/calibration/capture-closed` | POST | One-click closed baseline calibration |
| `/api/calibration/capture-open` | POST | One-click open limit calibration |
| `/api/tag/printable.pdf` | GET | Download marker PDF template |
| `/api/tag/printable.png` | GET | Download marker PNG template |
| `/api/ws` | WebSocket | Real-time telemetry stream |

**State transitions:**

```
stationary ──motion──► opening/closing ──stopped──► stationary
motion_detected ──vision──► opening/closing/stationary
```

The `motion_detected` intermediate state bridges the gap between Scrypted's motion detection
and the vision system catching up with the actual door position.

### `backend/vision/detector.py` — Computer Vision Engine

OpenCV-based marker detection and position interpolation.

**Detection pipeline:**
1. Search for ArUco marker ID #0 in the frame
2. Apply CLAHE contrast enhancement (standard) or gamma + aggressive CLAHE (low-light)
3. Spatial validation: reject detections outside configured tracking corridors
4. Interpolate vertical center pixel position between `y_closed` and `y_open`
5. Apply `DetectionSmoother` for temporal consistency
6. Generate visual HUD: elevation ruler, bounding box, confidence tag, progress bar

**Smoother logic:**
- Keeps a 30-frame rolling window of detections
- When the marker is briefly missed, the smoother uses the last known position
- Miss threshold dampening prevents single-frame drops from causing state changes
- Works well in low-light and with motion blur

**Low-light/IR mode:**
- Detects darkness by checking mean frame brightness against `LOWLIGHT_BRIGHTNESS_THRESHOLD` (80)
- Applies gamma correction (0.55) with a pre-computed 256-entry LUT (~0.5ms)
- Follows with aggressive CLAHE (clipLimit=4.0, tileGridSize=4x4)

### `snapshot.py` — Camera Capture

Simple HTTP client that fetches snapshots from a Scrypted webhook URL.

- Handles self-signed SSL (`verify=False`)
- Saves atomically (write to temp, rename)
- Supports custom output directories and filenames
- Reads `SCRYPTED_WEBHOOK_URL` from environment or CLI argument

### `calibrate.py` — CLI Calibration Tool

Command-line interface for setting and inspecting calibration:

- `--wizard` — interactive step-by-step setup
- `--status` — compare stored calibration against live camera
- `--set-closed` — set current view as floor baseline
- `--set-open` — set current view as ceiling limit
- `--disable-status` / `--enable-status` — toggle tracking override

Calibration is stored in `calibration.json` and hot-reloaded by all consumers.

### `generate_printable_marker.py` — Marker Generator

Creates US Letter (8.5×11) 300 DPI marker sheets with verification rulers:

- Vector PDF: `templates/aruco_marker_letter.pdf`
- High-res PNG: `templates/aruco_marker_letter.png`

### `frontend/` — React Dashboard

Vite + React SPA. Dark glassmorphism theme. Served from `frontend/dist`.

**Components:**
- `StatusRail` — system status, motion indicators, action buttons
- `ElevationPanel` — door percentage gauge, status headline, door schematic
- `TelemetryRail` — 5-column telemetry grid (polling freq, confidence, latency, corridor, frame)
- `CameraFeed` — live HUD overlay with scan-line animation and crosshair marks
- `ActivityLog` — chronological event list

## MQTT Topics

| Topic | Direction | Description |
|---|---|---|
| `garage_camera/status` | → Broker | LWT (online/offline), retained |
| `garage_camera/door/state` | → Broker | Door state |
| `garage_camera/door/position` | → Broker | Integer 0–100 |
| `garage_camera/door/confidence` | → Broker | Detection confidence (%) |
| `garage_camera/door/inference_ms` | → Broker | Inference time (ms) |
| `garage_camera/door/poll_interval` | → Broker | Current polling frequency |
| `garage_camera/door/attributes` | → Broker | JSON diagnostic metadata |
| `garage_camera/annotated/image` | → Broker | Live annotated camera feed |
| `garage_camera/motion/detected` | → Broker | Motion state (detected/clear) |
| `garage_camera/door/set` | ← Bridge | Commands: OPEN, CLOSE, STOP |
| `garage_camera/trigger` | ← Bridge | External button trigger (fast polling) |
| `garage_camera/scan` | ← Bridge | Force immediate scan |
| `garage_camera/calibrate/closed` | ← Bridge | Set floor baseline |
| `garage_camera/calibrate/open` | ← Bridge | Set ceiling limit |
| `garage_camera/calibrate/result` | → Bridge | JSON calibration result |
| `garage_camera/status_disabled/set` | ← Bridge | Disable tracking |
| `garage_camera/status_disabled/state` | → Bridge | Retained disable state |
| `scrypted/device/{id}/property/motionDetected` | Scrypted → Broker | Motion true/false |
| `garage_camera/motion/device/{id}` | → Broker | Per-camera motion state |

## Configuration

| Variable | Default | Description |
|---|---|---|
| `MQTT_BROKER` | `localhost` | Broker hostname |
| `MQTT_PORT` | `1883` | Broker port |
| `MQTT_CLIENT_ID` | `garage` | Client ID sent to MQTT broker |
| `MQTT_USER` | `""` | Username |
| `MQTT_PASSWORD` | `""` | Password |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | HA discovery prefix |
| `SCRYPTED_WEBHOOK_URL` | *(internal)* | Camera snapshot endpoint |
| `SCRYPTED_MOTION_DEVICE_IDS` | `34` | Comma-separated Scrypted camera IDs |
| `SCRYPTED_MOTION_TOPIC_PATTERN` | `/{did}/motionDetected` | Motion topic pattern |
| `POLL_INTERVAL_IDLE` | `3.0` | Seconds between scans when stationary |
| `POLL_INTERVAL_MOVING` | `0.8` | Seconds between scans when moving |
| `TRIGGER_FAST_POLL_DURATION` | `30.0` | Fast polling window after trigger/motion |
| `WEB_DASHBOARD_ENABLED` | `false` | Start the embedded dashboard (`true/1/yes/on`) |
| `WEB_PORT` | `8080` | HTTP port for dashboard (only when enabled) |
| `HA_URL` | `""` | Home Assistant URL |
| `HA_TOKEN` | `""` | HA long-lived access token |
| `HA_TRIGGER_BUTTON` | *(see .env.example)* | Physical actuator entity in HA |

## Development

```bash
# Virtual environment
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# Frontend
cd frontend && npm install && npm run build

# Run services
python -m backend                                # MQTT bridge (dashboard off by default)
python -m backend --web                          # same, with the dashboard enabled
python -m backend.web.web_dashboard --port 8080 # Dashboard only
docker compose up -d                             # Vision tracker in Docker

# Tests (stdlib unittest, no extra dependency)
.venv/bin/python -m unittest discover -s tests -t . -v

# CLI tools
./.venv/bin/python -m backend.scripts.calibrate --wizard
./.venv/bin/python -m backend.vision.detector --track
./.venv/bin/python -m backend.vision.snapshot --check
```

## Exit Codes (CLI Tools)

| Code | Meaning |
|---|---|
| 0 | Door is closed (0%) |
| 1 | Door is open or partially open (>0%) |
| 2 | Network or file error |

## Tag Mounting Guide

| Panel | Car Occlusion | Tracking | Recommendation |
|---|---|---|---|
| 2 or 3 (middle) | None | 0–80% continuous | Strongly recommended |
| 4 (top) | None | Binary only (tilts into ceiling at 15–20%) | Use if % tracking not needed |
| 1 (bottom) | High | Full travel empty, blocked with car | Avoid if parking inside |

**Print at Scale: 100%.** Do not use "Fit to Page". Verify with a physical ruler before mounting.
