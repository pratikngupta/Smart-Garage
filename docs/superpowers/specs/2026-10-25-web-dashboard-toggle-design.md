# Web Dashboard Toggle — Design

Date: 2026-10-25 · Size: small change · Status: for approval

## Intent and why

The Garage Camera tracker is controlled almost entirely from Home Assistant over MQTT.
The embedded web dashboard is a debug/observability convenience, but it is always on:
it starts a FastAPI + uvicorn server and, more importantly, its libraries are imported
at process start even when nobody is looking at it. That is resident memory the app
does not need. Measured on this machine (venv Python 3.14):

- base process: ~15 MB
- after `cv2` + `numpy` (needed by the detector regardless): ~52 MB
- after `fastapi` + `uvicorn` (only the dashboard needs these): ~86 MB
- after `backend.mqtt.bridge` (which pulls the web module in): ~95 MB

So roughly 34 MB plus the server thread, the cached annotated JPEG, and the websocket
machinery are spent on a UI that is usually unused.

## Goals

- `WEB_DASHBOARD_ENABLED` controls whether the dashboard starts; **default off**.
- When off, the FastAPI/uvicorn stack is never imported, so its memory is never touched.
- Every Home Assistant control keeps working: door open/close/stop commands, trigger,
  on-demand scan, calibrate-closed, calibrate-open, status-disable, motion topics,
  discovery, camera image feed, attributes.
- A local run can still turn the dashboard on without touching `.env` (`--web`).

## Non-goals

- A runtime on/off toggle from Home Assistant without restarting the container.
- A separate dashboard container/service.
- Removing or rewriting the dashboard or the React frontend.

## Anti-goals

- "Disabled" that still loads the web stack (that would not fix the memory cost).
- Any change in MQTT topics, HA entities, or calibration behaviour.
- Silent breakage of `python -m backend.web.web_dashboard` standalone mode.

## Constraints

- `DashboardState` (`GLOBAL_STATE`) is shared in-process state used by both the bridge
  and the dashboard; it cannot simply be deleted.
- `backend/mqtt/calibration.py` (the HA MQTT calibration path) does not use `GLOBAL_STATE`,
  so calibration is independent of the dashboard already.
- Traefik routes `garage.webninja.me` to port 8080. With the dashboard off, that route
  returns 502 — expected, since there is nothing there.

## Approaches considered

1. **Env var only.** `WEB_DASHBOARD_ENABLED` read in `config.py`, skip `start_web_server()`.
   Cheap, but the ~34 MB web stack is still imported. Rejected: doesn't solve the memory problem.
2. **Env var + lazy web stack (chosen).** Move `DashboardState` to a dependency-free
   `backend/state.py`; `bridge.py` imports only that; `backend.web.web_dashboard` is
   imported inside `run()` only when enabled. Trades one new module and a few import
   changes for actually keeping the web stack out of memory.
3. **Separate dashboard container.** True "not needed at runtime", but requires either a
   duplicated vision loop or IPC to share state, plus compose/Traefik changes. Rejected as
   disproportionate for this need.

## Decided design

**Configuration (`backend/mqtt/config.py`)**
- `DEFAULT_WEB_ENABLED` = `WEB_DASHBOARD_ENABLED` parsed as a boolean, default `False`.
  Accepted truthy values: `true`, `1`, `yes`, `on` (case-insensitive).
- `WEB_HOST` stays as-is for standalone runs.

**CLI (`backend/mqtt/cli.py`)**
- Replace `--no-web` with `--web` / `--no-web` using `argparse.BooleanOptionalAction`,
  defaulting to the env value, so `--web` wins over a false env var and `--no-web` wins
  over a true one. Startup banner prints the dashboard as Enabled/Disabled.

**Shared state (`backend/state.py`, new)**
- Contains `DashboardState`, `GLOBAL_STATE`, `GLOBAL_LOOP`, and `generate_standby_frame()`
  (it uses `cv2`/`numpy`, which the tracker already loads, so it stays dependency-light).
- No FastAPI, uvicorn, or starlette imports. `ws_clients` holds plain websocket objects;
  `broadcast_ws` keeps using `GLOBAL_LOOP` + `asyncio.run_coroutine_threadsafe`.

**Bridge (`backend/mqtt/bridge.py`)**
- Remove the top-level `from backend.web.web_dashboard import GLOBAL_STATE, start_web_server`.
- `enable_web` defaults to `DEFAULT_WEB_ENABLED`.
- Import `start_web_server` inside `run()` under `if self.enable_web:`, wrapped in the
  existing try/except so a missing/failed dashboard never kills the bridge.
- All existing `if self.enable_web:` guarded `GLOBAL_STATE` writes stay as they are.

**Dashboard (`backend/web/web_dashboard.py`)**
- Import `GLOBAL_STATE`, `DashboardState`, `GLOBAL_LOOP`, `generate_standby_frame` from
  `backend.state`; set `GLOBAL_LOOP` in the FastAPI lifespan as today.
- HTTP endpoints (scan, trigger, calibrate, status-disable, websocket) unchanged.

**Deployment**
- `docker-compose.yml`: pass `WEB_DASHBOARD_ENABLED=${WEB_DASHBOARD_ENABLED:-false}`.
- `.env.example`: document the variable with the default and how to enable it.
- README / KNOWLEDGE / architecture.md: note the dashboard is off by default and how to
  turn it on.

## Left to the builder

- Exact ordering of the refactor; no behavioural change is expected beyond the toggle.

## Verification plan

- `python -c "import backend.mqtt.bridge"` + RSS measurement: fastapi/uvicorn must no
  longer appear in the loaded modules, RSS drop of roughly 30-35 MB versus today.
- Run `python -m backend` with the default env: no listener on 8080, MQTT discovery and
  state publishing still normal.
- Run with `WEB_DASHBOARD_ENABLED=true` (and with `--web`): dashboard served, telemetry
  and calibration endpoints reachable.
- Confirm HA-side calibration still works via MQTT topics with the dashboard off.
