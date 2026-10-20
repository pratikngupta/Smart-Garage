# Garage Camera Snapshot Tool

Python utility to capture snapshots from the Scrypted Webhook endpoint and save them locally.

## Setup

A virtual environment (`.venv`) has been created in this folder with all dependencies installed.

If you ever need to recreate it:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

### 1. Basic snapshot (saves timestamped image to `snapshots/` folder)

```bash
./.venv/bin/python snapshot.py
```
*(Or activate the virtualenv first: `source .venv/bin/activate && python snapshot.py`)*

### 2. Custom Output Folder

```bash
./.venv/bin/python snapshot.py -o /path/to/custom_folder
```

### 3. Custom Filename

```bash
./.venv/bin/python snapshot.py -f latest.jpg
```

### 4. Custom Webhook URL

You can pass the URL as a CLI argument or via the `SCRYPTED_WEBHOOK_URL` environment variable:

```bash
./.venv/bin/python snapshot.py --url "https://YOUR_SERVER_IP:10443/endpoint/@scrypted/webhook/public/34/YOUR_WEBHOOK_TOKEN"
```

## CLI Options

The script tracks the garage door's position as it moves up or down using an ArUco fiducial marker (`DICT_4X4_50`, ID #0).

### Printable Tag (Maximum US Letter Sheet)
A ready-to-print full-page template is provided in both vector PDF and 300 DPI high-resolution PNG:
- **Vector PDF**: `templates/aruco_marker_letter.pdf` (Download directly from web dashboard or print at 100% scale)
- **High-Res PNG**: `templates/aruco_marker_letter.png`
- **Re-generate**: Run `./.venv/bin/python generate_printable_marker.py`

> [!TIP]
> **Print Setting**: Always select **Scale: 100%** (Do **NOT** choose "Fit to Page" or "Shrink to Printable Area"). A 1-inch and 50-mm calibration ruler is printed at the bottom of the sheet to verify exact scale with a physical ruler.

### Tag Mounting Location (Middle vs. Top Section)

| Placement | Car Occlusion | Travel Tracking | Recommendation |
|---|---|---|---|
| **Panel 2 or 3 (Middle Section)** | **None** (clears sedan & SUV hoods) | **0% to ~80% continuous % tracking** before entering ceiling curve | **Strongly Recommended** |
| **Panel 4 (Top Section)** | **None** (highest point on door) | **Binary (Closed vs. Open)**; tilts into ceiling within first 15–20% of lifting | Use only if continuous % tracking is not needed |
| **Panel 1 (Bottom Section)** | **High Risk** (blocked by car bumper/hood) | Tracks full travel when car is absent | Avoid if parking cars inside |

---

## Calibration Tool (`calibrate.py`)

Calibration is stored in `calibration.json` and automatically hot-reloaded by `detector.py`, `ha_mqtt/ package`, and the web dashboard without needing container restarts.

```bash
# 1. Interactive step-by-step wizard
./.venv/bin/python calibrate.py --wizard

# 2. Check current calibration vs live camera detection
./.venv/bin/python calibrate.py --status

# 3. One-click calibration from live camera
./.venv/bin/python calibrate.py --set-closed   # Run when door is closed
./.venv/bin/python calibrate.py --set-open     # Run when door is open
```

---

### 1. Check Status and Percentage During Snapshot

```bash
# Capture snapshot and check door status + open percentage
./.venv/bin/python snapshot.py --check

# Capture snapshot, check status, and save an annotated visual image with ruler & progress bar
./.venv/bin/python snapshot.py --check -a
```

### 2. Standalone Detection Script (`detector.py`)

Check an existing image or fetch a single live frame:

```bash
# Check any saved snapshot
./.venv/bin/python detector.py snapshots/snapshot_20261004_142457.jpg -a

# Fetch a live frame from the camera and check
./.venv/bin/python detector.py --live -a
```

### 3. Continuous Real-Time Tracking As the Door Moves (`--track`)

To watch the door's movement in real-time as it goes up or down:

```bash
# Continuously track live camera feed (polls every 1.0s, press Ctrl+C to stop)
./.venv/bin/python detector.py --track

# Custom polling frequency and duration
./.venv/bin/python detector.py --track --interval 0.5 --duration 20
```

Sample output:
```text
=================================================================
       GARAGE DOOR REAL-TIME MOVEMENT TRACKER
=================================================================
[14:33:02] ● IDLE     | [-------------------------]   0% | Status: CLOSED         | Conf: 93%
[14:33:04] ▲ OPENING  | [######-------------------]  26% | Status: PARTIALLY_OPEN | Conf: 91%
[14:33:06] ▲ OPENING  | [##############-----------]  58% | Status: PARTIALLY_OPEN | Conf: 89%
[14:33:08] ▲ OPENING  | [####################-----]  84% | Status: PARTIALLY_OPEN | Conf: 88%
[14:33:10] ▲ OPENING  | [#########################] 100% | Status: OPEN           | Conf: 25%
```

### Exit Codes (For Automations / Home Assistant / Cron)
- Exit code `0`: Garage door is **CLOSED** (0%)
- Exit code `1`: Garage door is **OPEN** or **PARTIALLY OPEN** (>0%)
- Exit code `2`: Network or file error

---

## Home Assistant Integration (MQTT Auto-Discovery)

The bridge package [ha_mqtt/](file:///Users/pratik/Developer/garage-camera/ha_mqtt) publishes standard MQTT Auto-Discovery topics so Home Assistant automatically creates the entities with **zero manual YAML configuration**.

### Entities Created in Home Assistant:
1. **`cover.garage_door`**:
   - Device class: `garage`
   - States: `closed`, `open`, `opening`, `closing`
   - Position: `0%` (closed) to `100%` (fully open) with a slider!
2. **`sensor.garage_door_confidence`**:
   - Detection confidence percentage (`%`).
3. **`binary_sensor.garage_camera_motion`** (aggregate):
   - Device class: `motion`
   - State: `detected` or `clear`
   - Published when **any** configured Scrypted camera detects motion.
4. **`binary_sensor.garage_camera_motion_{deviceId}`** (per-camera):
   - One binary sensor per Scrypted camera device ID (e.g., `binary_sensor.garage_camera_motion_34`, `binary_sensor.garage_camera_motion_41`).
   - Allows Home Assistant automations to trigger based on specific cameras.
4. **`camera.garage_door_status_camera`**:
   - Live annotated camera frame showing the height ruler, door position line, and progress bar directly on your HA dashboard!

---

### Running the Home Assistant MQTT Bridge

#### Option A: Running with Python
```bash
./.venv/bin/python -m ha_mqtt \
  --broker 10.0.0.100 \
  --user homeassistant \
  --password secret
```

Or pass via environment variables (or create `.env` from [.env.example](file:///Users/pratik/Developer/garage-camera/.env.example)):
```bash
export MQTT_BROKER="10.0.0.100"
export MQTT_USER="homeassistant"
export MQTT_PASSWORD="secret"
./.venv/bin/python -m ha_mqtt
```

#### Option B: Running with Docker / Docker Compose (Includes MQTT Broker)

The provided [docker-compose.yml](file:///Users/pratik/Developer/garage-camera/docker-compose.yml) now bundles both:
1. **`mosquitto`**: The MQTT broker running on port `1883`.
2. **`garage-camera-ha`**: The camera vision tracker that automatically connects to the broker and publishes discovery topics to Home Assistant.

To run:

```bash
docker compose up -d
```

View live logs:
```bash
docker compose logs -f
```

#### Connecting Home Assistant to this Broker:
In your Home Assistant dashboard:
1. Go to **Settings** -> **Devices & Services** -> **Add Integration**.
2. Search for **MQTT** and click configure.
3. Enter:
   - **Broker**: The IP address of this machine running Docker.
   - **Port**: `1883`
   - **Username / Password**: `mosquitto` / `mosquitto` (configured in `mosquitto/config/pwfile` and `.env`).
4. Home Assistant will immediately discover:
   - `cover.garage_camera_vision`
   - `sensor.garage_camera_door_position` (0% to 100%)
   - `sensor.garage_camera_detection_confidence`
   - `camera.garage_camera_status_camera`

---

## Motion Detection (Scrypted MQTT Plugin — Multi-Camera)

When the Scrypted MQTT Plugin is configured, motion events from **any configured camera** automatically trigger fast vision polling — the system immediately switches to high-frequency camera scanning to capture whether the garage door actually opened or closed in response.

### How It Works

```
Scrypted Cameras ──publishes──▶ Mosquitto broker
  (device 34, 41, 42)         /34/motionDetected, /41/motionDetected, /42/motionDetected
                                       │
                            ha_mqtt/ package subscribes to ALL configured devices
                                       │
                              triggers fast polling (0.8s intervals)
                                       │
                           vision detects ArUco marker → updates door state
```

### Configuration

1. **Enable the MQTT Plugin** in Scrypted Console → Plugins → MQTT:
   - Broker: `mosquitto` (or the IP of your Mosquitto instance)
   - Port: `1883`
   - Username: `mosquitto` (or your configured user)
   - Password: `mosquitto` (or your configured password)

2. **Configure device IDs**: Set `SCRYPTED_MOTION_DEVICE_IDS` in `.env` (comma-separated):
   ```bash
   SCRYPTED_MOTION_DEVICE_IDS=34,41,42
   ```
   Find your camera device IDs in the Scrypted Devices list. Each camera publishes to `/{id}/motionDetected` by default.

   **Custom topic path** (optional): If your Scrypted instance uses the property topic instead:
   ```bash
   SCRYPTED_MOTION_TOPIC_PATTERN=scrypted/device/{did}/property/motionDetected
   ```

### What Happens on Motion

1. Scrypted camera(s) detect motion → publish `true` to the configured motion topic for each active device
2. Our app subscribes to ALL configured device topics, receives `true`
3. Publishes `"detected"` to `garage_camera/motion/detected` (available as `binary_sensor.garage_camera_motion` in HA)
4. Engages fast polling for `TRIGGER_FAST_POLL_DURATION` (default `30s`)
5. Vision tracker polls camera at `POLL_INTERVAL_MOVING` (default `0.8s`) intervals
6. Detects ArUco marker position → determines if door opened/closed
7. Updates `cover.garage_door` state in Home Assistant

### Testing the Connection

Verify Scrypted is publishing to the broker:

```bash
# Start a one-off listener on the Mosquitto container
docker exec -it garage_mosquitto mosquitto_sub -t "scrypted/#" -v
```

Then trigger motion in Scrypted and confirm you see messages on `/{id}/motionDetected`.

---

## Modern Live Web Dashboard (`http://<ip>:8080`)

A built-in glassmorphic web dashboard is served directly on port `8080` (or configured via `WEB_PORT`):

- **Live 3D SVG Door Simulation**: Slats dynamically slide up and down with the actual garage door.
- **Circular Precision Gauge**: Displays exact height percentage (0% to 100%).
- **Live Camera Stream with Vision HUD**: View real-time annotated camera feed with detection boxes, vertical ruler, and metrics overlay.
- **Hardware Benchmarks**: Real-time CV confidence, multi-scale template matching latency (ms), and vertical corridor tracking coordinates.
- **Interactive Controls**: Trigger door operation and force instant camera scans.
- **Live Event Feed**: Chronological log of recent door motion and status transitions.

### Accessing the Web Dashboard:
- **Locally**: Open `http://localhost:8080`
- **From Docker / Homelab**: Open `http://<homelab-ip>:8080`
- **In Home Assistant**: Add as a Lovelace Webpage Card (`http://<homelab-ip>:8080`)

### REST API Endpoints:
- `GET /api/status`: JSON telemetry (`status`, `open_percent`, `confidence`, `inference_ms`, `motion`, `events`)
- `GET /api/snapshot`: Latest annotated camera frame JPEG
- `POST /api/scan`: Force an immediate camera capture and vision inference
- `POST /api/trigger`: Trigger garage door operation (also engages fast polling)
### Running Standalone Dashboard:
```bash
./.venv/bin/python web_dashboard.py --port 8080
```

---

## Integrating with your existing `cover.garage_door`

If you have a relay or trigger button (like `button.garage_smart_garage_garage_door_trigger`) and want to replace unreliable binary sensors, see [homeassistant_template_cover.yaml](file:///Users/pratik/Developer/garage-camera/homeassistant_template_cover.yaml).

Simply paste the YAML into your `configuration.yaml`. It links your physical button to the OpenCV camera vision states with a native 0-100% position slider!


