# Garage Camera Vision

Tracks your garage door position using a camera and a printed ArUco marker.
No mechanical sensors. No wiring changes. Just OpenCV, MQTT, and Home Assistant.

## What This Does

You print a square fiducial marker, stick it on a garage door panel, and point a camera at it.
The system reads the marker's vertical position in each frame and converts that to a percentage
(0% = closed, 100% = open). It talks to Home Assistant over MQTT so you get a proper cover entity
with a 0-100% position slider.

That's it.


## How It Works (Technical)

The door position is derived from a printed ArUco fiducial marker, not a
mechanical sensor. The marker is stuck on a garage door panel and a camera
watches it; the system reads the marker's vertical position in each frame and
maps it to a 0-100% door position.

![Printable ArUco marker for the garage door](templates/aruco_marker_printable.png)

### Detection pipeline

```
camera snapshot (Scrypted webhook / HTTP)
        |
        v
   cv2.aruco detect marker #0  (DICT_4X4_50)
        |
        +-- marker found ----> center_y in frame
        |                         |
        |                         v
        |                  map y between y_closed and y_open
        |                         |
        |                         v
        |                  position % (0 = closed, 100 = open)
        |
        +-- marker missed ----> miss ladder / hold last known
        |
        v
   MQTT cover entity (position, state)
```

### Calibration

Calibration records what "closed" and "open" look like in the camera frame:

```bash
./.venv/bin/python -m backend.scripts.calibrate --wizard   # interactive
./.venv/bin/python -m backend.scripts.calibrate --set-closed
./.venv/bin/python -m backend.scripts.calibrate --set-open
./.venv/bin/python -m backend.scripts.calibrate --status
```

The bounds (`y_closed`, `y_open`) live in `calibration.json` and are
hot-reloaded everywhere, so no restart is needed. A marker read below
`y_closed`, outside the door frame, or at an implausible position is treated
as a miss rather than a fabricated reading.

### Motion-driven polling

When Scrypted reports motion near the garage door (via the MQTT motion topics
for the configured device IDs), the tracker switches to fast polling
(`POLL_INTERVAL_MOVING`, default 0.8s) instead of idle polling
(`POLL_INTERVAL_IDLE`, default 3.0s), then returns to idle after
`TRIGGER_FAST_POLL_DURATION` (default 30s). This keeps position updates
responsive while the door is moving without burning CPU while it is stationary.

### Robustness

- A missed marker never fabricates a position; the miss ladder holds the last
  known state instead of guessing.
- Camera failures feed the state-machine miss ladder, so a broken camera does
  not silently report a wrong position.
- The MQTT bridge uses a race-free command mailbox and off-thread HA presses
  with bounded retry, so a slow or failing Home Assistant call cannot block
  the detection loop.

### Home Assistant integration

MQTT auto-discovery creates the entities automatically: a `cover.garage_door`
with a 0-100% position slider, confidence and inference-time sensors, motion
binary sensors, a live annotated camera, scan/calibrate buttons, and a disable
switch for maintenance or direct sunlight.

## Quick Start

### Prerequisites

- A camera that can send snapshots via HTTP (Scrypted webhook, RTSP stream, anything)
- An MQTT broker (external Mosquitto, EMQX, Home Assistant addon, etc.)
- Home Assistant (optional, but that's the whole point)

### One-command setup

```bash
cp .env.example .env
# Edit .env with your camera webhook URL and MQTT broker host/credentials
docker compose up -d
```

That starts the vision tracker and connects it to Home Assistant over MQTT. The web dashboard
is **off by default** — set `WEB_DASHBOARD_ENABLED=true` in `.env` to also serve it at
`http://<ip>:9090` (or `http://<ip>:8080`).

The bridge connects to your MQTT broker and Home Assistant automatically discovers all entities.

## Calibrate

The first thing you need to do is tell the system what "closed" and "open" look like
in your camera's frame.

```bash
# Interactive wizard (recommended for first setup)
./.venv/bin/python -m backend.scripts.calibrate --wizard

# Or set each bound manually
./.venv/bin/python -m backend.scripts.calibrate --set-closed   # run when the door is fully closed
./.venv/bin/python -m backend.scripts.calibrate --set-open     # run when the door is fully open

# Check calibration against a live snapshot
./.venv/bin/python -m backend.scripts.calibrate --status
```

Calibration lives in `calibration.json` and gets hot-reloaded everywhere — no restart needed.

## Motion Detection

When Scrypted detects motion near the garage door, this system switches to fast polling
(0.8s instead of 3s) and checks whether the door actually moved.

To enable it:

1. Make sure Scrypted's MQTT plugin is publishing to your broker
2. Set your camera device IDs in `.env`:

```bash
SCRYPTED_MOTION_DEVICE_IDS=34,41,42
```

Each device publishes motion to the configured topic pattern (default: `/{id}/motionDetected`).
If your Scrypted instance uses the property topic instead, override the pattern:

```bash
SCRYPTED_MOTION_TOPIC_PATTERN=scrypted/device/{did}/property/motionDetected
```

Motion from any configured camera triggers fast polling for 30 seconds (configurable via
`TRIGGER_FAST_POLL_DURATION`). The vision system then reads the ArUco marker to determine
if the door responded.

## Printable Marker

A full-page template is provided for US Letter:

- Vector PDF: `templates/aruco_marker_letter.pdf`
- High-res PNG: `templates/aruco_marker_letter.png`

Print at **Scale: 100%**. Do not use "Fit to Page". A calibration ruler at the bottom of
the sheet lets you verify exact scale with a physical ruler before mounting.

### Where to put the tag

Middle panels work best for most doors. Bottom panels get occluded by car bumpers.
Top panels only give you binary open/closed detection since the tag tilts into the
ceiling curve after about 15% travel.

| Panel | Car Occlusion | Tracking Quality | Verdict |
|---|---|---|---|
| 2 or 3 (middle) | None | 0–80% continuous tracking | Best choice |
| 4 (top) | None | Binary only | OK if you don't need % |
| 1 (bottom) | High | Full travel when empty, blocked with car | Avoid |

## Standalone Tools

You don't need the full stack running to use these scripts.

```bash
# Take a snapshot and check door position
./.venv/bin/python snapshot.py --check

# Interactive real-time tracking (Ctrl+C to stop)
./.venv/bin/python detector.py --track

# Check a saved image
./.venv/bin/python detector.py snapshots/snapshot_20261004_142457.jpg -a
```

Exit codes are designed for cron or HA automations:

- `0` — Door is closed (0%)
- `1` — Door is open or partially open
- `2` — Error (network, file read, etc.)

## Web Dashboard

Built into the tracker but **off by default** — everything you need day-to-day is in Home
Assistant (covers, sensors, buttons, calibration). Turn it on when you want to watch the
vision pipeline directly:

```bash
WEB_DASHBOARD_ENABLED=true docker compose up -d   # container
./.venv/bin/python -m backend --web               # local run
```

Calibration, door commands, scans and the disable switch all work through MQTT whether or not
the dashboard is running.

When enabled, it is a dark-mode HUD with glassmorphism over the live camera feed:

- Live door simulation (slats move with the actual door)
- Circular elevation gauge
- Real-time camera feed with detection bounding boxes
- Telemetry: confidence, inference latency, polling interval
- Event log of all status changes
- Buttons to trigger the door and force scans

Access at `http://<ip>:8080` (or configure `WEB_PORT`).

REST API is available too:

| Endpoint | Method | What |
|---|---|---|
| `/api/status` | GET | JSON telemetry |
| `/api/snapshot` | GET | Latest annotated frame |
| `/api/scan` | POST | Force a camera scan |
| `/api/trigger` | POST | Trigger the door (engages fast polling) |

Standalone mode (dashboard only, with its own camera polling loop):

```bash
./.venv/bin/python -m backend.web.web_dashboard --port 8080
```

## Home Assistant Entities

The MQTT bridge publishes Auto-Discovery topics, so HA creates these automatically:

- `cover.garage_door` — position slider, states: closed/open/opening/closing
- `sensor.garage_door_confidence` — detection confidence percentage
- `sensor.garage_door_inference_ms` — CV inference time
- `sensor.garage_door_polling_interval` — current poll frequency
- `binary_sensor.garage_camera_motion` — aggregate motion (any camera)
- `binary_sensor.garage_camera_motion_{id}` — per-camera motion sensors
- `camera.garage_door_status_camera` — live annotated feed
- `button.garage_camera_scan_now` — force a scan
- `button.garage_camera_calibrate_closed/open` — one-click calibration
- `switch.garage_camera_disable_status` — disable tracking (maintenance/sunlight)

## Configuration

| Variable | Default | What |
|---|---|---|
| `WEB_DASHBOARD_ENABLED` | `false` | Start the embedded web dashboard (`true/1/yes/on`) |
| `WEB_PORT` | `8080` | Dashboard HTTP port (only used when enabled) |
| `SCRYPTED_WEBHOOK_URL` | *(your webhook)* | Camera snapshot endpoint |
| `MQTT_BROKER` | `localhost` | Broker hostname or IP |
| `MQTT_PORT` | `1883` | Broker port |
| `MQTT_CLIENT_ID` | `garage` | Client ID sent to MQTT broker |
| `MQTT_USER` | *(empty)* | Username |
| `MQTT_PASSWORD` | *(empty)* | Password |
| `MQTT_DISCOVERY_PREFIX` | `homeassistant` | HA discovery prefix |
| `SCRYPTED_MOTION_DEVICE_IDS` | `34` | Comma-separated camera IDs for motion |
| `SCRYPTED_MOTION_TOPIC_PATTERN` | `/{did}/motionDetected` | Motion topic pattern |
| `POLL_INTERVAL_IDLE` | `3.0` | Seconds between scans when stationary |
| `POLL_INTERVAL_MOVING` | `0.8` | Seconds between scans when moving |
| `TRIGGER_FAST_POLL_DURATION` | `30.0` | Fast polling window after motion/trigger |
| `HA_URL` | *(empty)* | Home Assistant URL for button trigger |
| `HA_TOKEN` | *(empty)* | HA long-lived access token |
| `HA_TRIGGER_BUTTON` | *(see .env.example)* | Physical actuator entity in HA |

## Integrating with Existing Garage Door Controllers

If you already have a working `cover.garage_door` but want to add continuous
position tracking, just add the MQTT entities — they coexist with whatever
you already have. No need to replace your relay or button.

## Development

```bash
# Recreate virtualenv
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# Build frontend
cd frontend && npm install && npm run build

# Run services
python -m backend                                # MQTT bridge + dashboard
python -m backend.web.web_dashboard --port 8080 # Dashboard only (with updater)
docker compose up -d                             # Vision tracker in Docker
```

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Door position stuck at 0% or 100% | Calibration bounds wrong | Re-run `calibrate --wizard` with the door fully closed and fully open |
| `unavailable` state in Home Assistant | Camera snapshot endpoint unreachable | Check `SCRYPTED_WEBHOOK_URL` returns a JPEG; verify the camera is online |
| Position jumps wildly | Marker out of frame or lighting change | Re-check marker placement; add consistent lighting |
| Motion detection not triggering | Scrypted device IDs wrong | Set `SCRYPTED_MOTION_DEVICE_IDS` to the correct camera IDs from the Scrypted console |
| Dashboard not loading | `WEB_DASHBOARD_ENABLED` not set | Set it to `true` in `.env` and recreate the container |
| MQTT entities missing in HA | Discovery prefix mismatch or broker auth | Check `MQTT_DISCOVERY_PREFIX`, `MQTT_USER`, `MQTT_PASSWORD` |

## License

This project is provided for personal homelab use. See the repository for license details.
