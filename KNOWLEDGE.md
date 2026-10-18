# Smart Garage Camera Vision - Repository Knowledge Base

This document provides a comprehensive technical overview and operational guide for the **Smart Garage Camera Vision** door tracker repository.

---

## 1. System Overview & Architecture

The Smart Garage Camera Vision system replaces traditional, unreliable mechanical binary sensors (tilt sensors, magnetic reeds) with continuous, optical computer vision tracking. Using a single printed **ArUco marker** (`DICT_4X4_50`, ID #0) placed on an interior garage door panel, the system computes the door's exact elevation (0%–100%) and motion state in real time.

```mermaid
flowchart TD
    Cam[Garage Camera / Scrypted Webhook] -->|Snapshot JPEG| Snap[snapshot.py]
    Snap --> Det[detector.py: OpenCV ArUco & Smoother]
    Calib[calibration.json] -.->|Corridor & Limits| Det
    Det --> Telemetry[GLOBAL_STATE in web_dashboard.py]
    
    subgraph Services
        Bridge[ha_mqtt.py: MQTT Bridge Loop]
        Web[web_dashboard.py: FastAPI & Uvicorn]
    end

    Telemetry --> Bridge
    Telemetry --> Web
    
    Bridge -->|MQTT Discovery & States| HA[Home Assistant]
    HA -->|Commands & Triggers| Bridge
    
    Web -->|WebSocket /api/ws| SPA[Vite React Dashboard :8080]
    SPA -->|REST API Actions| Web
    
    subgraph Motion Detection
        ScryptedMQTT[Scrypted MQTT Plugin]
        ScryptedMQTT -->|publishes| Mosquitto[mosquitto:1883]
        Mosquitto -->|scrypted/device/{id}/property/motionDetected| Bridge
    end

    Bridge -.->|Auto-triggers fast polling on motion| Det
```

---

## 2. Core Modules & Responsibilities

### `ha_mqtt.py` (Primary Production Service)
- **Role**: Main background runner and Home Assistant integration bridge.
- **MQTT Auto-Discovery**: Automatically configures Home Assistant entities:
  - `cover.garage_camera_vision` (states: closed/open/opening/closing, 0–100% position)
  - `sensor.garage_camera_door_position` (0% to 100%)
  - `sensor.garage_camera_confidence` (%)
  - `sensor.garage_camera_inference_time` (ms)
  - `sensor.garage_camera_polling_interval` (seconds)
  - `camera.garage_camera_annotated` (live annotated HUD camera feed)
  - `button.garage_camera_scan_now` (triggers immediate scan)
  - `button.garage_camera_calibrate_closed` (calibrates closed floor baseline)
  - `button.garage_camera_calibrate_open` (calibrates open ceiling limit)
  - `switch.garage_camera_disable_status` (dawn sunlight / maintenance override)
  - `binary_sensor.garage_camera_motion` (motion detection state: `detected` / `clear`)
- **Dynamic Adaptive Polling**:
  - `POLL_INTERVAL_IDLE` (default: `3.0s`): Used when door is stationary.
  - `POLL_INTERVAL_MOVING` (default: `0.8s`): Engaged during active door movement or for `TRIGGER_FAST_POLL_DURATION` (`30.0s`) after an actuator button press or motion detection event.
  - Uses an interruptible `threading.Event` (`wake_event`) to immediately wake from sleep when an external command is received.
- **Motion Detection via Scrypted MQTT Plugin (Multi-Camera)**:
  - Subscribes to `scrypted/device/{id}/property/motionDetected` for **all** device IDs listed in `SCRYPTED_MOTION_DEVICE_IDS` (comma-separated)
  - When any Scrypted camera publishes `true` (motion detected), the bridge:
    1. Publishes `"detected"` to `garage_camera/motion/detected`
    2. Publishes `"detected"` to `garage_camera/motion/device/{id}` (per-camera topic)
    3. Calls `trigger_fast_polling(source="motion")` to engage high-frequency vision polling
    4. Vision tracker captures camera frames at `POLL_INTERVAL_MOVING` intervals to determine if the door actually moved
  - When Scrypted publishes `false` (motion cleared) for a device, publishes `"clear"` to that device's topic
  - Motion is only cleared globally when **no** configured cameras report it
  - Auto-publishes individual `binary_sensor` entities to Home Assistant: `binary_sensor.garage_camera_motion_{deviceId}`
- **Resilience**: Features automatic MQTT reconnection with exponential retry backoff, and sets MQTT Last Will and Testament (LWT) for availability monitoring.

### `web_dashboard.py` (FastAPI Server & Telemetry Engine)
- **Role**: Embedded HTTP and WebSocket server running on port `8080`.
- **State Management**: Implements `DashboardState` (`GLOBAL_STATE`), providing thread-safe synchronization across the MQTT bridge, background updaters, and WebSocket clients.
- **Telemetry Endpoints**:
  - `GET /api/status`: JSON telemetry containing current elevation percentage, confidence, latency, active polling frequency, and event logs.
  - `GET /api/snapshot`: Streams the latest annotated camera frame (with standby reticle fallback).
  - `POST /api/scan`: Forces an on-demand snapshot capture and vision inference.
  - `POST /api/trigger`: Triggers door actuator and engages fast polling.
  - `POST /api/status/toggle`, `/api/status/disable`, `/api/status/enable`: Controls the status disabled override.
  - `GET /api/calibration`: Returns stored calibration parameters and live tag detection coordinates.
  - `POST /api/calibration/capture-closed`: One-click closed baseline calibration.
  - `POST /api/calibration/capture-open`: One-click open limit calibration.
  - `GET /api/tag/printable.pdf` & `printable.png`: Download printable marker sheets.
  - `WebSocket /api/ws`: Real-time streaming to connected web clients.

### `detector.py` (Computer Vision & Interpolation Engine)
- **Role**: OpenCV-based ArUco detection and position interpolation.
- **Detection Pipeline**:
  1. Searches for ArUco marker ID #0 using `cv2.aruco`.
  2. Applies multi-scale and contrast-enhancement (CLAHE) fallbacks for adverse lighting or night vision / IR mode.
  3. Spatial validation: Rejects marker detections lying outside the configured horizontal and vertical tracking corridors (`corridor_x_min_ratio`, `corridor_x_max_ratio`).
  4. Percentage calculation: Interpolates vertical pixel center (`cy`) between `y_closed` (0%) and `y_open` (100%).
  5. `DetectionSmoother`: Maintains temporal consistency with miss-threshold dampening to eliminate single-frame dropout flickers.
  6. Visual HUD generation: Draws architectural elevation rulers, target bounding boxes, confidence tags, and elevation progress bars.

### `snapshot.py` (Camera Capture Client)
- **Role**: Fetches high-resolution snapshots from Scrypted Webhook URLs or RTSP streams.
- Handles self-signed SSL certificates (`verify=False`) and saves frames atomically.

### `calibrate.py` (CLI & Wizard Calibration)
- **Role**: Command-line interface for calibrating travel bounds and corridors.
- Commands:
  - `python calibrate.py --wizard`: Step-by-step interactive configuration.
  - `python calibrate.py --status`: Current vs. live camera diagnostics.
  - `python calibrate.py --set-closed`: Calibrates current view as floor baseline.
  - `python calibrate.py --set-open`: Calibrates current view as top limit.
  - `python calibrate.py --disable-status` / `--enable-status`: Mutes/unmutes tracking.

### `generate_printable_marker.py` (Marker Generator)
- **Role**: Generates print-ready US Letter (8.5 × 11 in) 300 DPI vector PDF and PNG files with exact 1-inch and 50-mm verification rulers.

### `frontend/` (Vite + React SPA)
- **Role**: Modern, dark glassmorphism dashboard served from `frontend/dist`.
- **Components**:
  - `StatusRail.jsx`: System status bar with pilot lamps, camera online status, motion detection (with camera count), and action buttons.
  - `ElevationPanel.jsx`: Door percentage display, status headline, controls, door elevation schematic, and Scrypted motion source indicator.
  - `TelemetryRail.jsx`: 5-column responsive telemetry grid (Polling Frequency, Confidence %, Inference Latency, Corridor Y, Frame).
  - `CameraFeed.jsx`: Double-buffered zero-flicker live HUD camera feed with telemetry footer, scan-line animation, and corner crosshair marks.
  - `ActivityLog.jsx`: Chronological event audit log.

---

## 3. MQTT Topic Reference

| Topic | Direction | Description |
|---|---|---|
| `garage_camera/status` | Bridge → Broker | LWT Availability (`online` / `offline`), retained |
| `garage_camera/door/state` | Bridge → Broker | Door state (`closed`, `open`, `opening`, `closing`) |
| `garage_camera/door/position` | Bridge → Broker | Integer position (`0` to `100` %) |
| `garage_camera/door/confidence` | Bridge → Broker | Detection confidence percentage (`0.0` to `100.0` %) |
| `garage_camera/door/inference_ms` | Bridge → Broker | Detection inference latency in milliseconds |
| `garage_camera/door/poll_interval` | Bridge → Broker | Current polling frequency in seconds (`0.8` or `3.0`) |
| `garage_camera/door/attributes` | Bridge → Broker | JSON diagnostic metadata |
| `garage_camera/annotated/image` | Bridge → Broker | Live annotated JPEG camera feed |
| `garage_camera/motion/detected` | Bridge → Broker | Motion state (`detected` / `clear`), retained |
| `garage_camera/door/set` | Broker → Bridge | Actuator commands (`OPEN`, `CLOSE`, `STOP`) |
| `garage_camera/trigger` | Broker → Bridge | External button trigger notification (engages fast polling) |
| `garage_camera/scan` | Broker → Bridge | Triggers immediate camera snapshot & detection |
| `garage_camera/calibrate/closed` | Broker → Bridge | Calibrates current position as closed baseline |
| `garage_camera/calibrate/open` | Broker → Bridge | Calibrates current position as open limit |
| `garage_camera/calibrate/result` | Bridge → Broker | JSON status report of calibration execution |
| `garage_camera/status_disabled/set` | Broker → Bridge | Sets disabled override (`ON` / `OFF`) |
| `garage_camera/status_disabled/state` | Broker → Bridge | Retained state of disabled override (`ON` / `OFF`) |
| `scrypted/device/{id}/property/motionDetected` | Scrypted → Broker | Motion state (`true` / `false`) — subscribed by bridge for all configured device IDs |
| `garage_camera/motion/device/{id}` | Bridge → Broker | Per-camera motion state (`detected` / `clear`) — one topic per Scrypted device |

---

## 4. Tag Mounting & Physical Placement Guide

| Placement | Car Occlusion Risk | Travel Tracking | Recommendation |
|---|---|---|---|
| **Panel 2 or 3 (Middle Section)** | **None** (clears SUV & truck hoods) | **0% to ~80% continuous % tracking** before entering ceiling curve | **Strongly Recommended** |
| **Panel 4 (Top Section)** | **None** (highest door panel) | **Binary (Closed vs. Open)**; tilts into horizontal ceiling within 15–20% | Use only if % tracking is not needed |
| **Panel 1 (Bottom Section)** | **High Risk** (blocked by car bumpers/hoods) | Full travel when empty, occluded when parked | Not recommended |

> [!IMPORTANT]
> **Printing Instructions**: Print `templates/aruco_marker_letter.pdf` at **Scale: 100%**. Do not use "Fit to Printable Area". Verify the printed 1-inch / 50-mm calibration ruler with a physical ruler before mounting.

---

## 5. Configuration & Environment Variables

| Variable | Default | Description |
|---|---|---|
| `MQTT_BROKER` | `localhost` | MQTT broker hostname or IP |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USER` | `""` | MQTT username |
| `MQTT_PASSWORD` | `""` | MQTT password |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | Home Assistant MQTT discovery prefix |
| `SCRYPTED_WEBHOOK_URL` | *(internal)* | Scrypted camera snapshot webhook endpoint |
| `SCRYPTED_MOTION_DEVICE_IDS` | `34` | Comma-separated Scrypted camera device IDs for motion detection (find in Scrypted Devices list, e.g. `34,41,42`) |
| `POLL_INTERVAL_IDLE` | `3.0` | Polling frequency (seconds) when stationary |
| `POLL_INTERVAL_MOVING` | `0.8` | Polling frequency (seconds) during active movement |
| `TRIGGER_FAST_POLL_DURATION` | `30.0` | Duration (seconds) of fast polling after actuator trigger or motion detection |
| `WEB_PORT` | `8080` | HTTP port for FastAPI & React dashboard |
| `HA_URL` | `""` | Optional Home Assistant URL (e.g. `http://10.0.0.100:8123`) |
| `HA_TOKEN` | `""` | Long-lived access token for HA REST API button trigger |
| `HA_TRIGGER_BUTTON` | `button.garage_smart_garage_garage_door_trigger` | Physical actuator button entity in HA |

---

## 6. Development & Build Commands

```bash
# 1. Virtual Environment
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Rebuilding the Frontend React SPA
cd frontend
npm install
npm run build    # Compiles into frontend/dist/
npm run lint     # Oxlint static analysis

# 3. Running Services Locally
python ha_mqtt.py                       # Runs full MQTT bridge + embedded dashboard
python web_dashboard.py --port 8080     # Runs standalone dashboard with updater

# 4. Running with Docker Compose
docker compose up -d                    # Bundles Mosquitto MQTT + Camera Tracker
docker compose logs -f
```
