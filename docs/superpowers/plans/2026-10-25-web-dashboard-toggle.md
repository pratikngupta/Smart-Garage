# Web Dashboard Toggle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the web dashboard opt-in via `WEB_DASHBOARD_ENABLED` (default off), and keep the FastAPI/uvicorn stack out of memory when it is off.

**Architecture:** Shared live telemetry state moves from `backend/web/web_dashboard.py` into a dependency-free `backend/state.py`, so the MQTT bridge never imports the web stack. `backend.web.web_dashboard` is imported only inside `HomeAssistantMQTTBridge._start_web_server()`, which is called only when the toggle is on.

**Tech Stack:** Python 3.14 (venv), stdlib `unittest` (no new dependency — pytest is not installed), argparse, FastAPI/uvicorn (dashboard only), docker-compose.

**Spec:** `docs/superpowers/specs/2026-10-25-web-dashboard-toggle-design.md`

## Global Constraints

- Default for `WEB_DASHBOARD_ENABLED` is **off** (`False`) when unset or empty.
- Truthy env values are exactly `1`, `true`, `yes`, `on`, case-insensitive, surrounding whitespace ignored; every other value is falsy.
- `--web` / `--no-web` CLI flags override the environment variable.
- No MQTT topic, HA discovery entity, or calibration behaviour may change.
- Tests run from the repo root: `./.venv/bin/python -m unittest discover -s tests -t . -v`.
- Python floor: 3.9+ (`argparse.BooleanOptionalAction`); the venv is 3.14.8.

## Review Focus

- `WEB_DASHBOARD_ENABLED=""` (what `${VAR:-}` expands to in compose) must mean **off**, not on — tested in Task 1.
- Mixed-case values like `TRUE` / `On` must mean on — tested in Task 1.
- Enabling the dashboard on a port already in use must not kill the bridge — tested in Task 3.
- Standalone `python -m backend.web.web_dashboard` must still share one state object with the bridge — tested in Task 2.
- The legacy `--no-web` flag must keep working — tested in Task 4.
- `--web` on the command line must beat a false env var — tested in Task 4.

---

### Task 1: Boolean environment parsing in config

**Files:**
- Modify: `backend/mqtt/config.py` (after line 8, where `DEFAULT_WEB_PORT` is defined)
- Create: `tests/test_config.py`

**Interfaces:**
- Produces: `def _env_flag(name: str, default: bool = False) -> bool` in `backend/mqtt/config.py`; `DEFAULT_WEB_ENABLED: bool`; `DEFAULT_WEB_HOST: str` (from `WEB_HOST`, default `"0.0.0.0"`).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_config.py
import importlib, os
from unittest import TestCase
from unittest.mock import patch
from backend.mqtt import config

class EnvFlagTests(TestCase):
    def _flag(self, value):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": value}, clear=False):
            return config._env_flag("WEB_DASHBOARD_ENABLED", False)

    def test_unset_is_false(self):
        env = dict(os.environ); env.pop("WEB_DASHBOARD_ENABLED", None)
        with patch.dict(os.environ, env, clear=True):
            assert config._env_flag("WEB_DASHBOARD_ENABLED", False) is False

    def test_empty_string_is_false(self):
        assert self._flag("") is False

    def test_truthy_values(self):
        for v in ("true", "TRUE", "1", "yes", "ON", "  true "):
            assert self._flag(v) is True, v

    def test_falsy_values(self):
        for v in ("false", "0", "no", "off", "banana"):
            assert self._flag(v) is False

    def test_default_is_respected(self):
        with patch.dict(os.environ, {}, clear=True):
            assert config._env_flag("WEB_DASHBOARD_ENABLED", True) is True

class DefaultWebEnabledTests(TestCase):
    def test_module_default_is_false_when_env_unset(self):
        env = {k: v for k, v in os.environ.items() if k != "WEB_DASHBOARD_ENABLED"}
        with patch.dict(os.environ, env, clear=True):
            reloaded = importlib.reload(config)
            assert reloaded.DEFAULT_WEB_ENABLED is False
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: FAIL with `AttributeError: module 'backend.mqtt.config' has no attribute '_env_flag'`

- [ ] **Step 3: Implement in `backend/mqtt/config.py`**

Add `_env_flag(name: str, default: bool = False) -> bool` returning `False` for missing/empty values and otherwise `raw.strip().lower() in {"1", "true", "yes", "on"}`. Then:

```python
DEFAULT_WEB_ENABLED = _env_flag("WEB_DASHBOARD_ENABLED", False)
DEFAULT_WEB_HOST = os.environ.get("WEB_HOST", "0.0.0.0")
```

- [ ] **Step 4: Run the test to verify it passes**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/config.py tests/test_config.py
git commit -m "feat: add WEB_DASHBOARD_ENABLED env parsing (default off)"
```

---

### Task 2: Shared telemetry state in `backend/state.py`

**Files:**
- Create: `backend/state.py`
- Modify: `backend/web/web_dashboard.py:34-41` (remove `DEFAULT_PORT`, `DEFAULT_HOST`, `GLOBAL_LOOP`), `:44-69` (`generate_standby_frame`), `:70-347` (`DashboardState` + `GLOBAL_STATE`), lifespan at `:352-355`
- Create: `tests/test_state.py`

**Interfaces:**
- Consumes: `IDLE_INTERVAL`, `MOVING_INTERVAL`, `SCRYPTED_MOTION_DEVICE_IDS`, `DEFAULT_WEB_PORT`, `DEFAULT_WEB_HOST` from `backend/mqtt/config.py`; `DetectionSmoother`, `load_calibration` from `backend/vision/detector.py`.
- Produces: `backend/state.py` with `generate_standby_frame() -> bytes`, `class DashboardState`, `GLOBAL_STATE: DashboardState`. `DashboardState` gains instance attribute `self.loop: Optional[asyncio.AbstractEventLoop] = None` replacing the module-level `GLOBAL_LOOP`; `broadcast_ws()` uses `self.loop`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_state.py
import asyncio, os, subprocess, sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
from backend import state

REPO_ROOT = str(Path(__file__).resolve().parents[1])

class StateModuleTests(TestCase):
    def test_state_import_does_not_pull_web_stack(self):
        out = subprocess.run([sys.executable, "-c",
            "import backend.state, sys; print('fastapi' in sys.modules, 'uvicorn' in sys.modules)"],
            capture_output=True, text=True, cwd=REPO_ROOT).stdout.strip()
        assert out == "False False", out

    def test_standby_frame_is_jpeg(self):
        assert state.generate_standby_frame()[:2] == b"\xff\xd8"

    def test_update_and_status_roundtrip(self):
        with patch.dict(os.environ, {"POLL_INTERVAL_IDLE": "3.0", "POLL_INTERVAL_MOVING": "0.8"}):
            st = state.DashboardState()
        st.update({"status": "OPENING", "open_percent": 42, "confidence": 0.9,
                  "inference_ms": 12.0, "tag_detected": True, "y_pos": 500,
                  "tag_panel": "middle"}, motion="opening", jpeg_bytes=b"\xff\xd8x")
        d = st.get_status_dict()
        assert d["status"] == "OPENING" and d["open_percent"] == 42
        assert st.get_latest_jpeg() == b"\xff\xd8x"

    def test_set_status_disabled_locks_state(self):
        st = state.DashboardState()
        st.set_status_disabled(True)
        assert st.status_disabled and st.status == "DISABLED" and st.open_percent == 0

class DashboardUsesSharedState(TestCase):
    def test_dashboard_uses_the_same_global_state(self):
        from backend.web import web_dashboard
        assert web_dashboard.GLOBAL_STATE is state.GLOBAL_STATE

    def test_lifespan_stores_loop_on_state(self):
        from backend.web import web_dashboard
        async def run():
            with web_dashboard.lifespan(web_dashboard.app):
                assert state.GLOBAL_STATE.loop is asyncio.get_running_loop()
        asyncio.run(run())
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'backend.state'`

- [ ] **Step 3: Create `backend/state.py`**

Move `generate_standby_frame` (`web_dashboard.py:44-69`) and `DashboardState` + `GLOBAL_STATE = DashboardState()` (`web_dashboard.py:70-347`) verbatim into `backend/state.py`. In `DashboardState.__init__` add `self.loop: Optional[asyncio.AbstractEventLoop] = None`; in `broadcast_ws` replace `GLOBAL_LOOP` with `self.loop`. Do not import FastAPI, uvicorn, starlette, or `FastAPI` websocket types — the `ws_clients` list stays untyped. Polling-interval defaults come from `backend.mqtt.config` rather than re-reading `os.environ`.

- [ ] **Step 4: Rewire `backend/web/web_dashboard.py`**

Delete the moved code and the module-level `DEFAULT_PORT` / `DEFAULT_HOST` / `GLOBAL_LOOP`; add:

```python
from backend import state
from backend.mqtt.config import DEFAULT_WEB_PORT
from backend.state import GLOBAL_STATE, generate_standby_frame
```

In `lifespan`, set `state.GLOBAL_STATE.loop = asyncio.get_running_loop()` (no `global` statement). `DEFAULT_WEB_HOST` comes from `backend.mqtt.config`. All endpoint bodies stay as-is.

- [ ] **Step 5: Run the tests to verify they pass**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: PASS

- [ ] **Step 6: Commit**

```bash
git add backend/state.py backend/web/web_dashboard.py tests/test_state.py
git commit -m "refactor: extract shared dashboard state into backend/state.py"
```

---

### Task 3: Lazy web stack in the bridge

**Files:**
- Modify: `backend/mqtt/bridge.py:15` (top-level web import), `:70-71` (constructor params), `:376-381` (`run()`), add `_start_web_server()` method
- Create: `tests/test_bridge_lazy_web.py`

**Interfaces:**
- Consumes: `DEFAULT_WEB_ENABLED`, `DEFAULT_WEB_PORT` from `backend/mqtt/config.py`; `GLOBAL_STATE` from `backend.state`.
- Produces: `HomeAssistantMQTTBridge(enable_web: bool = DEFAULT_WEB_ENABLED)`, `def _start_web_server(self) -> Optional[Any]` (returns the uvicorn wrapper or `None`).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_bridge_lazy_web.py
import subprocess, sys, types
from pathlib import Path
from unittest import TestCase
from backend.mqtt.bridge import HomeAssistantMQTTBridge

REPO_ROOT = str(Path(__file__).resolve().parents[1])

def _probe(src: str) -> str:
    return subprocess.run([sys.executable, "-c", src], capture_output=True, text=True, cwd=REPO_ROOT).stdout.strip()

class LazyWebTests(TestCase):
    def test_importing_bridge_does_not_load_web_stack(self):
        assert _probe("import backend.mqtt.bridge, sys; print('fastapi' in sys.modules, 'uvicorn' in sys.modules)") == "False False"

    def test_disabled_bridge_never_loads_web_stack(self):
        src = ("import backend.mqtt.bridge as b, sys; "
               "x = b.HomeAssistantMQTTBridge(enable_web=False); x._start_web_server(); "
               "print('fastapi' in sys.modules, 'uvicorn' in sys.modules)")
        assert _probe(src) == "False False"

    def test_enabled_bridge_starts_server(self):
        stub = types.ModuleType("backend.web.web_dashboard")
        sentinel = object()
        stub.start_web_server = lambda **kw: sentinel
        sys.modules["backend.web.web_dashboard"] = stub
        try:
            bridge = HomeAssistantMQTTBridge(enable_web=True)
            assert bridge._start_web_server() is sentinel
        finally:
            sys.modules.pop("backend.web.web_dashboard", None)

    def test_server_start_failure_is_swallowed(self):
        stub = types.ModuleType("backend.web.web_dashboard")
        def boom(**kw): raise OSError("port already in use")
        stub.start_web_server = boom
        sys.modules["backend.web.web_dashboard"] = stub
        try:
            bridge = HomeAssistantMQTTBridge(enable_web=True, web_port=8080)
            assert bridge._start_web_server() is None
        finally:
            sys.modules.pop("backend.web.web_dashboard", None)
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/bin/python -m unittest tests.test_bridge_lazy_web -v`
Expected: FAIL — `AttributeError: 'HomeAssistantMQTTBridge' object has no attribute '_start_web_server'` and the import probe prints `True True`.

- [ ] **Step 3: Implement `_start_web_server` in `backend/mqtt/bridge.py`**

Delete `from backend.web.web_dashboard import GLOBAL_STATE, start_web_server`; add `from backend.state import GLOBAL_STATE`. In `__init__`, `enable_web: bool = DEFAULT_WEB_ENABLED`. Add the method that imports inside the guard so the web stack is loaded only when needed:

```python
    def _start_web_server(self):
        if not self.enable_web:
            return None
        try:
            from backend.web.web_dashboard import start_web_server
            return start_web_server(port=self.web_port, host="0.0.0.0", start_updater=False)
        except Exception as e:
            print(f"Warning: Failed to start web dashboard server on port {self.web_port}: {e}", file=sys.stderr)
            return None
```

In `run()`, replace the inline `if self.enable_web:` block with `self.web_server = self._start_web_server()`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/bridge.py tests/test_bridge_lazy_web.py
git commit -m "perf: load FastAPI/uvicorn only when the dashboard is enabled"
```

---

### Task 4: CLI surface (`--web` / `--no-web`)

**Files:**
- Modify: `backend/mqtt/cli.py` (`--no-web` argument, banner line, bridge construction)
- Create: `tests/test_cli.py`

**Interfaces:**
- Consumes: `_env_flag` and `DEFAULT_WEB_PORT` from `backend/mqtt/config.py`.
- Produces: `def build_parser() -> argparse.ArgumentParser` and `def parse_args(argv: list[str] | None = None) -> argparse.Namespace`, with `args.enable_web: bool` and `args.web_port: int`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_cli.py
import os
from unittest import TestCase
from unittest.mock import patch
from backend.mqtt.cli import parse_args

class CliWebFlagTests(TestCase):
    def test_default_is_off(self):
        with patch.dict(os.environ, {}, clear=True):
            assert parse_args([]).enable_web is False
    def test_env_turns_it_on(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "true"}, clear=True):
            assert parse_args([]).enable_web is True
    def test_web_flag_beats_false_env(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "false"}, clear=True):
            assert parse_args(["--web"]).enable_web is True
    def test_no_web_flag_beats_true_env(self):
        with patch.dict(os.environ, {"WEB_DASHBOARD_ENABLED": "true"}, clear=True):
            assert parse_args(["--no-web"]).enable_web is False
    def test_legacy_flag_and_port_still_parse(self):
        args = parse_args(["--no-web", "--web-port", "9090"])
        assert args.enable_web is False and args.web_port == 9090
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `./.venv/bin/python -m unittest tests.test_cli -v`
Expected: FAIL with `ImportError: cannot import name 'parse_args'`

- [ ] **Step 3: Implement in `backend/mqtt/cli.py`**

Split `main()` into `build_parser()` + `parse_args(argv)`. The dashboard flag must read the environment when the parser is built (not at module import), so it stays testable:

```python
    parser.add_argument(
        "--web",
        action=argparse.BooleanOptionalAction,
        default=_env_flag("WEB_DASHBOARD_ENABLED", False),
        help="Enable the embedded web dashboard (--web / --no-web; env WEB_DASHBOARD_ENABLED)",
    )
```

Replace `enable_web=not args.no_web` with `enable_web=args.enable_web`, and print `Web Dashboard : Enabled/Disabled` plus the port in the banner.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `./.venv/bin/python -m unittest discover -s tests -t . -v`
Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/cli.py tests/test_cli.py
git commit -m "feat: --web/--no-web CLI toggle defaulting to WEB_DASHBOARD_ENABLED"
```

---

### Task 5: Deployment, docs, and the memory measurement

**Files:**
- Modify: `docker-compose.yml` (environment block), `.env.example`, `README.md:31,122-133,169`, `KNOWLEDGE.md:47,114,182,197-198`, `architecture.md:53,114,207-209`

**Interfaces:**
- Consumes: `WEB_DASHBOARD_ENABLED` semantics from Task 1.
- Produces: compose service that passes the variable with a false default; documented toggle.

- [ ] **Step 1: Add the variable to compose**

In `docker-compose.yml`, under `environment:` add:

```yaml
      - WEB_DASHBOARD_ENABLED=${WEB_DASHBOARD_ENABLED:-false}
```

Keep the existing port mapping and Traefik labels unchanged — with the dashboard off the route simply has nothing listening.

- [ ] **Step 2: Document the toggle**

In `.env.example`, above `WEB_PORT`, add:

```dotenv
# Web Dashboard (off by default; HA/MQTT is the control surface)
# Set to true/1/yes/on to start the embedded dashboard for debugging/calibration
WEB_DASHBOARD_ENABLED=false
```

In README.md and KNOWLEDGE.md, state that the dashboard is off by default and that `WEB_DASHBOARD_ENABLED=true` (or `python -m backend --web`) turns it on; note that HA-side controls and MQTT calibration work regardless.

- [ ] **Step 3: Verify the memory saving is real**

Run and compare max RSS of the two import paths:

```bash
./.venv/bin/python -c "import resource; import backend.mqtt.bridge; print('bridge RSS MB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)"
./.venv/bin/python -c "import resource; import backend.web.web_dashboard; print('with web RSS MB', resource.getrusage(resource.RUSAGE_SELF).ru_maxrss/1024)"
```

Expected: the first is roughly 30-35 MB lower than the second (baseline before this change: 95 MB vs 86 MB for bridge vs web stack).

- [ ] **Step 4: Smoke-test both modes**

```bash
# off (default): no listener on 8080, MQTT discovery still published
./.venv/bin/python -m backend --broker localhost --port 1883 &   
# then: WEB_DASHBOARD_ENABLED=true python -m backend → dashboard banner printed, GET /api/status returns JSON
```

Expected: with the dashboard off, `curl -s localhost:8080/api/status` fails to connect; with it on, it returns telemetry JSON, and `garage_camera/door/state` publishing is identical in both runs.

- [ ] **Step 5: Commit**

```bash
git add docker-compose.yml .env.example README.md KNOWLEDGE.md architecture.md
git commit -m "docs+deploy: web dashboard is opt-in via WEB_DASHBOARD_ENABLED"
```
