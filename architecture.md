# Architecture

This document covers how the pieces fit together. If you're looking for setup instructions,
go to [README.md](README.md).

## System Diagram

```
                         ┌──────────────────────┐
                         │  Scrypted MQTT Plugin  │
                         │  publishes motion      │
                         └──────────┬───────────┘
                                    │  scrypted/device/.../motionDetected
                         ┌──────────▼───────────┐
                         │    Mosquitto Broker    │
                         │    port 1883           │
                         └──┬──────────┬──────────┘
                            │          │
        ┌───────────────────┘          └───────────────────┐
        │                                                  │
┌───────▼────────┐                            ┌────────────▼────────┐
│  backend/mqtt  │                            │  backend/web        │
│  Bridge loop   │◄─────shares───────────────►│  GLOBAL_STATE       │
│                │       thread-safe dict       │  (lock-protected) │
│  - subscribes  │                            └────────────┬────────┘
│    to motion   │                                         │
│  - detects     │                    ┌────────────────────┼────────────────────┐
│    ArUco via   │                    │                    │                    │
│    vision/     │                    │                    │                    │
│  - publishes   │                    │                    │                    │
│    to HA       │                    ▼                    ▼                    ▼
└───────┬────────┐            ┌──────────────┐   ┌──────────────┐   ┌──────────────┐
        │          │            │  MQTT Topics  │   │  WebSocket   │   │  REST API  │
        └──────────┘            │              │   │  /api/ws     │   │  FastAPI   │
                                └──────────────┘   └──────────────┘   └──────────────┘
                                        │
                                        ▼
                              ┌──────────────────┐
                              │  Home Assistant   │
                              │  Auto-discovery   │
                              └──────────────────┘
```

## Data Flow

1. `snapshot.py` fetches a JPEG from the camera webhook URL
2. `detector.py` runs OpenCV on the frame:
   - Preprocesses (CLAHE for contrast, gamma lift for low-light)
   - Detects ArUco marker ID #0
   - Reads its vertical center pixel
   - Interpolates between calibrated y_closed and y_open
   - Applies `DetectionSmoother` for temporal stability
3. Results flow into `DashboardState` (a single shared object in `backend/state.py`)
4. From there:
   - The MQTT bridge reads state and publishes to Home Assistant
   - The web server streams to the React SPA via WebSocket
   - The background updater thread keeps polling at adaptive intervals

## Module Map

### `detector.py` — Computer Vision Core

Single responsibility: turn a raw image into a structured detection dict.

Key functions:

- `find_aruco_marker(img, target_id)` — finds the marker, returns position data
- `detect_garage_status(img_color)` — full pipeline: find marker → interpolate → classify
- `DetectionSmoother` — temporal filter that dampens single-frame drops
- `load_calibration()` / `save_calibration()` — reads/writes `calibration.json` with mtime caching

The detector is deliberately standalone. It has no network dependencies. You can run `detector.py`
as a CLI tool against any saved image, or import it from anywhere.

Preprocessing pipeline:
- Normal frames → CLAHE (contrast-limited adaptive histogram equalization)
- Low-light frames → gamma correction (LUT-based, 0.55) → aggressive CLAHE
- Both paths check mean brightness to decide which to use

### `backend/mqtt/` — Home Assistant Integration Package

Modular MQTT implementation containing five components:

**config.py** — Everything is a constant. Reads env vars at import time.
- `SCRYPTED_MOTION_DEVICE_IDS` — parsed from env var, comma-separated
- `SCRYPTED_MOTION_TOPIC_PATTERN` — topic pattern with `{did}` placeholder
- `SCRYPTED_MOTION_TOPICS` — generated list, e.g. `['/34/motionDetected']`
- `IDLE_INTERVAL`, `MOVING_INTERVAL`, `TRIGGER_FAST_POLL_DURATION`
- `is_fast_mode(now, fast_until, motion, mode)` — shared utility

**bridge.py** — The main loop. `HomeAssistantMQTTBridge` class:
- Connects to Mosquitto, publishes LWT for availability
- Subscribes to motion topics, command topics, calibration topics
- Runs the tracking loop: `detect_garage_status` → `DashboardState.update` → publish MQTT
- Handles HA button triggers via REST API (optional)
- Implements fast polling with `threading.Event` wake mechanism

**calibration.py** — Handles `/calibrate/closed` and `/calibrate/open` MQTT commands.
Uses `take_snapshot` to grab a live frame, finds the ArUco marker, updates calibration.json.

**discovery.py** — Builds HA MQTT Auto-Discovery payloads for all entities.
Called once at startup so HA creates everything automatically.

**motion.py** — `MotionTracker` class:
- Tracks per-camera motion flags
- `any_active` property = is any camera reporting motion right now?
- `is_motion_topic(topic)` checks if a topic belongs to a Scrypted camera
- `parse_motion(payload)` normalizes "true"/"false"/"TRUE"/"1"/etc.

### `backend/state.py` — State Container

`DashboardState` (`GLOBAL_STATE`) holds all live telemetry. Thread-safe with a reentrant lock.
Both the MQTT bridge and the dashboard modify this same object. It imports nothing from the web
stack, so the tracker runs without FastAPI/uvicorn when the dashboard is switched off.

### `backend/web/` — HTTP Server (optional)

Started only when `WEB_DASHBOARD_ENABLED` is true. Serves two purposes:
1. **HTTP server** — FastAPI app serving:
   - Static React SPA from `frontend/dist`
   - REST endpoints for status, snapshots, triggers, calibration
   - WebSocket endpoint for real-time telemetry push

2. **Background updater** — `run_standalone_updater` runs a loop when the web server
   is used standalone. Polls the camera, runs detection, updates state.

State transitions:
- `stationary` → `opening`/`closing` (door moved)
- `opening`/`closing` → `stationary` (door stopped, confirmed for 2 frames)
- `stationary` → `motion_detected` (Scrypted camera triggered, before vision confirms)
- `motion_detected` → `opening`/`closing`/`stationary` (vision caught up)

Polling logic:
- `polling_mode == "moving"` → always poll at `POLL_INTERVAL_MOVING`
- `polling_mode == "idle"` and (`now < fast_until` or `motion != stationary`) → fast
- Otherwise → `POLL_INTERVAL_IDLE`
- `wake_event` allows immediate interruption (for scan commands, trigger commands)

### `snapshot.py` — Camera Client

Gets JPEGs from remote URLs. Simple.

- Supports Scrypted webhook URL with authentication
- Handles self-signed SSL (`verify=False`)
- Saves atomically (write to temp file, rename)
- Returns path to saved file

### `calibrate.py` — CLI Calibration Tool

Command-line interface wrapping `detector.py` and `save_calibration()`:
- `--wizard` — interactive step-by-step setup
- `--set-closed` / `--set-open` — one-shot calibration from live camera
- `--status` — shows current calibration vs what the camera actually sees
- `--disable-status` / `--enable-status` — toggle tracking override

### `generate_printable_marker.py` — Tag Generator

Creates `templates/aruco_marker_letter.pdf` and `.png` — 300 DPI, US Letter, with
a physical calibration ruler for scale verification.

### `frontend/` — React SPA

Built with Vite. Served from `frontend/dist` by the FastAPI server.

Components:
- **StatusRail** — top bar: system lamp, motion count, action buttons
- **ElevationPanel** — main display: door % gauge, status text, door schematic
- **TelemetryRail** — metrics: confidence, inference ms, polling freq, corridor coords
- **CameraFeed** — live video with HUD overlay, scan-line animation, crosshair marks
- **ActivityLog** — chronological event list

State is consumed from `/api/status` JSON via WebSocket. Polls on reconnect.

## Configuration Resolution Order

Env vars override everything. Code-level defaults are fallbacks:

1. Environment variable (highest priority)
2. `.env` file (loaded by Docker Compose via `env_file`)
3. Hardcoded default in config.py (lowest priority)

## Calibration Storage

`calibration.json` — JSON file with versioned schema. Merged with `DEFAULT_CALIBRATION`
at load time so new fields get sensible defaults without breaking old configs.

Caching strategy:
- File is read once at import, cached in memory
- Re-read on mtime change (lazy invalidation)
- Writes use atomic replace (write temp, rename)

Default values are for a 2304x1296 camera at a typical two-car garage. They work out of
the box for some setups but nearly everyone needs to run calibration first.

## Error Handling

- **Camera offline** — standby frame with reticle is served; polling continues; motion detection
  doesn't require the vision camera
- **Marker not found** — system stays on last known state; no flicker thanks to `DetectionSmoother`
- **MQTT disconnected** — exponential backoff reconnect in bridge; LWT marks device offline in HA
- **Calibration file missing/corrupt** — falls back to `DEFAULT_CALIBRATION`, logs warning
- **HA REST API fails** — trigger still works via MQTT command topic; HA integration is optional

## Deployment Options

| Mode | What runs | Use case |
|---|---|---|
| Docker Compose | Tracker (dashboard off unless `WEB_DASHBOARD_ENABLED=true`) | Production container deployment |
| Python (`backend`) | Bridge; dashboard only with `--web` / env var | Local development / direct host |
| Python (`backend.web`) | Dashboard only, with updater | Quick standalone use |
| CLI only | `backend.vision`, `backend.scripts` | Testing, setup, automations |

## Key Design Decisions

1. **ArUco over neural nets** — Deterministic, fast (~5ms on Raspberry Pi 4), works in IR/night vision
   without training. Template matching is a fallback for when the marker isn't visible.

2. **Marker-based over edge detection** — No matter what the garage looks like (cluttered ceiling,
   fluorescent lights, seasonal decorations), the marker gives a reliable reference point.

3. **Temporal smoothing over frame-by-frame** — Single-frame detections are noisy. A 30-frame
   window with miss-threshold dampening means one dropped frame doesn't flip your door state.

4. **Adaptive polling over fixed rate** — 3s when stationary saves CPU and camera bandwidth.
   0.8s when moving catches the door's motion. 30s fast window after a button press ensures
   you don't miss the door responding to a trigger.

5. **MQTT Auto-Discovery over manual YAML** — Zero config for Home Assistant. New entities
   appear when the bridge starts. No config.yaml edits, no restarts.
