# Robust Garage Door State Detection — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the garage door state reported to Home Assistant trustworthy — never assert a position the vision system did not see, and say so when it cannot tell.

**Architecture:** Four one-way layers. `detector.py` decides whether a frame yields a *valid* detection and where; `position.py` filters those positions; `door_state.py` turns a stream of observations plus commanded intent into a confirmed door state through accumulated evidence; `bridge.py` publishes that state and stops making decisions of its own. The state machine and position filter are pure Python with no OpenCV or MQTT import, so they are testable exhaustively without a camera.

**Tech Stack:** Python 3, OpenCV, NumPy, paho-mqtt, Home Assistant MQTT discovery. No new dependencies.

**Spec:** `docs/superpowers/specs/2026-12-07-robust-door-state-detection-design.md`

## Global Constraints

- Python 3, and only `opencv-python`, `numpy`, `paho-mqtt`, `requests`, `pillow`, `fastapi`, `uvicorn`. **No new third-party dependencies.**
- `backend/vision/door_state.py` and `backend/vision/position.py` must **not** import `cv2`, `numpy`, `paho`, or anything from `backend.mqtt`. They are pure Python so tests run without heavy deps.
- Tests are `unittest.TestCase` classes in `tests/`, matching `tests/test_config.py`. No pytest — it is not installed.
- Test command: `python3 -m unittest discover -s tests -t .` run from the repo root.
- **Known broken baseline:** `.venv` is a broken symlink farm (`python3.14` → missing Homebrew binary). System `python3` is 3.13.14 and has `cv2`/`numpy` but **not** `paho`, `fastapi`, or `uvicorn`. As a result `python3 -m unittest discover -s tests -t .` currently reports **Ran 15 tests, errors=5** — every error is an `ImportError` for `uvicorn` or `paho`. Do not treat those five as regressions. Any task whose tests import `backend.mqtt.bridge` or `backend.web.web_dashboard` cannot run in this environment; verify those by inspection and by the pure-logic tests instead, and say so in the commit message.
- Existing MQTT topic names and HA discovery entity ids must not change. The one permitted addition is `garage_camera/door/availability`, wired into the cover only.
- All tunables come from `calibration.json`; no threshold literals in `bridge.py` or `state.py`.
- Commit after every task. Commit messages follow the repo's existing style: `feat:`, `fix:`, `refactor:`, `test:`, `docs:`.

## Review Focus

Failure modes the spec implies but no single task's happy-path test exercises. Each line names the test that pins it, in the task that owns the code.

1. **A resolution change mid-stream.** The camera restarts at a different resolution; `scale_x`/`scale_y` change, so `y_closed`, `y_open` and the corridor all move. A position measured before the change is in a different coordinate space and would read as a large spurious jump. → Pinned in Task 10 by `test_resolution_change_resets_position_history`.
2. **Degenerate calibration.** If `y_closed <= y_open`, `travel_px = max(1, y_closed - y_open)` clamps to 1 and every detection saturates to 0% or 100% with no error. A reasonable person expects a loud rejection, not silent saturation. → Pinned in Task 6 by `test_degenerate_calibration_is_rejected`.
3. **A detection exactly on a deadband boundary.** `open_percent == closed_deadband_percent` decides CLOSED versus PARTIALLY_OPEN. Off-by-one here flips the published HA state. → Pinned in Task 1 by `test_boundary_at_closed_deadband_is_not_closed`.
4. **Command churn inside the travel window.** Open, then close, then stop within 45 seconds. A stale `FAULT` firing for a superseded command would raise a false alarm on a door that is behaving normally. → Pinned in Task 3 by `test_superseded_command_does_not_raise_fault`.
5. **The clock source.** The machine takes `now` from each observation. If the bridge passes wall-clock time and NTP steps backwards, every timeout misbehaves — a fault that never fires, or one that fires instantly. → Pinned in Task 10 by `test_bridge_uses_monotonic_clock`.

---

### Task 1: Door state machine — config and terminal confirmation

**Files:**
- Create: `backend/vision/door_state.py`
- Test: `tests/test_door_state.py`

**Interfaces:**
- Consumes: nothing (first task).
- Produces:
  - `DoorStateConfig` — frozen dataclass with fields `closed_deadband_percent: float = 3.0`, `open_deadband_percent: float = 95.0`, `confirm_closed_frames: int = 3`, `confirm_open_frames: int = 2`, `miss_hold_frames: int = 4`, `travel_timeout_sec: float = 45.0`, `stall_frames: int = 5`, `stall_delta_percent: float = 1.0`, `health_window: int = 20`, `min_detection_rate: float = 0.6`, `motion_deadband_percent: float = 1.0`; classmethod `from_calibration(calib: Mapping[str, Any]) -> DoorStateConfig`.
  - `Observation` — frozen dataclass: `valid: bool`, `position_pct: Optional[float]`, `camera_ok: bool = True`, `now: float`.
  - `Command` — frozen dataclass: `kind: str` (`"open"` | `"close"` | `"stop"` | `"trigger"`), `direction: Optional[str]` (`"opening"` | `"closing"` | `None`), `at: float`.
  - `DoorState` — frozen dataclass: `state: str`, `ha_state: Optional[str]`, `position_pct: Optional[int]`, `motion: str`, `confirmed: bool`, `stale: bool`, `degraded: bool`, `fault: Optional[str]`, `last_confirmed_at: Optional[float]`, `detection_rate: float`, `reason: str`.
  - `DoorStateMachine(config: DoorStateConfig)` with `update(observation: Observation, command: Optional[Command] = None) -> DoorState` and `reset() -> None`.
  - Module constant `STATE_NAMES = ("CLOSED", "OPENING", "OPEN", "CLOSING", "STALLED", "UNKNOWN", "FAULT")`.

- [ ] **Step 1: Write the failing tests**

In `tests/test_door_state.py`, a helper that builds observations and drives the machine:

```python
def obs(valid=True, pct=None, camera_ok=True, now=0.0):
    return Observation(valid=valid, position_pct=pct, camera_ok=camera_ok, now=now)
```

Write these tests against a machine constructed with `DoorStateConfig()` and a `now` counter incremented by 1.0 per frame:

- `test_boots_unknown` — first observation at `pct=0` yields `state == "UNKNOWN"` and `ha_state is None`.
- `test_three_closed_frames_confirm_closed` — three observations at `pct=0` yield `state == "CLOSED"`, `ha_state == "closed"`, `confirmed is True`.
- `test_two_closed_frames_are_not_enough` — two observations at `pct=0` leave `state == "UNKNOWN"`.
- `test_two_open_frames_confirm_open` — three frames at `pct=0` then two at `pct=100` yield `state == "OPEN"`, `ha_state == "open"`.
- `test_boundary_at_closed_deadband_is_not_closed` — with the default `closed_deadband_percent=3.0`, three observations at `pct=3.0` confirm `CLOSED` (boundary is inclusive), and three at `pct=3.1` do not.
- `test_mid_travel_frame_does_not_confirm` — frames at `pct=0`, `pct=0`, then `pct=50` leave `state == "UNKNOWN"`; the closed-frame counter resets.
- `test_invalid_frame_breaks_confirmation` — two valid `pct=0` frames then one `valid=False` frame then a valid `pct=0` frame do not confirm `CLOSED`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: FAIL / ERROR with `ModuleNotFoundError: No module named 'backend.vision.door_state'`.

- [ ] **Step 3: Implement the module**

Create `backend/vision/door_state.py`. Pure Python: `from __future__ import annotations`, `dataclasses`, `typing` only. No `cv2`, no `numpy`, no project imports.

Implement `update()` to: increment a miss counter when the observation is invalid or `camera_ok` is False; otherwise maintain a consecutive-run counter for positions at or below `closed_deadband_percent` and at or above `open_deadband_percent`; confirm `CLOSED` at `confirm_closed_frames`, `OPEN` at `confirm_open_frames`; enter `OPENING`/`CLOSING` on a single frame whose position differs from the last valid position by more than `motion_deadband_percent`. Task 1 does not implement miss recovery, commands, stall or health — those are Tasks 2–4. Leave them as explicit, clearly commented stubs so the later tasks have a place to land.

`ha_state` mapping for Task 1: `CLOSED`→`"closed"`, `OPEN`→`"open"`, `OPENING`→`"opening"`, `CLOSING`→`"closing"`, `UNKNOWN`→`None`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: PASS, 7 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/door_state.py tests/test_door_state.py
git commit -m "feat: add door state machine with terminal confirmation"
```

---

### Task 2: Miss handling — hold, degrade, then UNKNOWN

**Files:**
- Modify: `backend/vision/door_state.py`
- Test: `tests/test_door_state.py`

**Interfaces:**
- Consumes: `DoorStateMachine.update`, `Observation`, `DoorStateConfig.miss_hold_frames` from Task 1.
- Produces: the miss-recovery branch of `update()`, and the `stale` / `degraded` fields on `DoorState` becoming meaningful.

- [ ] **Step 1: Write the failing tests**

- `test_miss_holds_last_state_as_stale` — confirm `CLOSED` with three frames, then one invalid observation: `state == "CLOSED"`, `stale is True`, `confirmed is True`.
- `test_miss_beyond_hold_degrades_but_keeps_state` — after `miss_hold_frames` (4) consecutive misses following a confirmed `CLOSED`: `state == "CLOSED"`, `degraded is True`, `ha_state == "closed"`.
- `test_miss_without_confirmed_state_goes_unknown` — start fresh, feed `miss_hold_frames` invalid observations: `state == "UNKNOWN"`, `ha_state is None`.
- `test_valid_frame_clears_stale_and_degraded` — after a degraded stretch, one valid observation at `pct=0` gives `stale is False` and `degraded is False`.
- `test_miss_never_produces_a_position` — while `stale` or `degraded`, `position_pct` is the last *seen* value, never a fabricated one; assert it equals the last valid position and is not `100`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: FAIL — the miss branch is still the Task 1 stub.

- [ ] **Step 3: Implement the miss branch**

Replace the Task 1 stub. On a miss, increment `miss_count`. Below `miss_hold_frames` with a prior state, return that state with `stale=True`. At or beyond `miss_hold_frames`: if a terminal state was previously confirmed, keep it and set `degraded=True`; otherwise return `UNKNOWN`. A valid observation resets `miss_count`, `stale` and `degraded`.

`position_pct` on a held or degraded state is the last valid position, or `None` if there never was one.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: PASS, 12 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/door_state.py tests/test_door_state.py
git commit -m "feat: degrade rather than fabricate position on detection misses"
```

---

### Task 3: Intent fusion — directed commands, toggle inference, STOP, FAULT

**Files:**
- Modify: `backend/vision/door_state.py`
- Test: `tests/test_door_state.py`

**Interfaces:**
- Consumes: `Command`, `DoorStateConfig.travel_timeout_sec`, and `update()`'s `command` parameter from Task 1.
- Produces: the command branch of `update()`; `DoorState.fault` and `DoorState.confirmed` become meaningful; `DoorStateMachine` records the active command window internally.

- [ ] **Step 1: Write the failing tests**

Use `Command(kind, direction, at)` with `now` advancing 1.0 per frame.

- `test_directed_open_enters_unconfirmed_opening` — confirm `CLOSED`, then `update(obs(pct=0), Command("open", "opening", t))`: `state == "OPENING"`, `confirmed is False`, `ha_state == "opening"`.
- `test_corroboration_confirms_the_move` — following the above, an observation at `pct=30` gives `confirmed is True`.
- `test_miss_during_commanded_move_holds_moving` — following a directed open, four invalid observations keep `state == "OPENING"` and do not go to `UNKNOWN`.
- `test_unobserved_move_raises_fault` — following a directed open, observations that never corroborate, with `now` advancing past `travel_timeout_sec`, give `state == "FAULT"` and `fault == "commanded_move_not_observed"`.
- `test_trigger_infers_direction_from_believed_state` — confirm `CLOSED`, then `update(obs(pct=0), Command("trigger", None, t))`: the machine infers `"opening"` and enters `OPENING`.
- `test_trigger_without_inferable_direction_stays_vision_only` — from a fresh `UNKNOWN` boot, `Command("trigger", None, t)` leaves `state == "UNKNOWN"` and records no expected direction.
- `test_stop_cancels_the_command_window` — following a directed open, `Command("stop", None, t)` clears the window; subsequent misses follow the normal Task 2 rules rather than holding `OPENING`.
- `test_superseded_command_does_not_raise_fault` — directed open, then directed close before `travel_timeout_sec` elapses, then corroboration of closing: `fault is None` at no point.
- `test_fault_clears_on_new_command` — after a fault, a new directed command gives `fault is None`.
- `test_fault_clears_on_confirmed_terminal` — after a fault, enough valid frames at `pct=0` confirm `CLOSED` and clear `fault`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: FAIL — the command branch is still the Task 1 stub.

- [ ] **Step 3: Implement the command branch**

Replace the Task 1 stub. On a command:

- `kind == "stop"`: clear the command window entirely.
- `kind in ("open", "close")`: use `command.direction` as given; enter the corresponding moving state with `confirmed=False`; record `commanded_at`.
- `kind == "trigger"`: infer `direction` from the machine's own believed state (`CLOSED`→`"opening"`, `OPEN`→`"closing"`); if not inferable, record the command with `direction=None` and rely on vision alone. Do not guess.

While a command window is open and unconfirmed: a miss holds the moving state and extends the window up to `travel_timeout_sec`; corroboration sets `confirmed=True`; reaching the opposite terminal and confirming clears the command; elapsing `travel_timeout_sec` without corroboration sets `state="FAULT"`, `fault="commanded_move_not_observed"`, keeping the last confirmed `ha_state`.

A new command always clears an existing `fault`. A confirmed terminal state clears `fault`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: PASS, 22 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/door_state.py tests/test_door_state.py
git commit -m "feat: fuse commanded intent with vision evidence in the door state machine"
```

---

### Task 4: Stall, camera health, and the unavailable mapping

**Files:**
- Modify: `backend/vision/door_state.py`
- Test: `tests/test_door_state.py`

**Interfaces:**
- Consumes: `DoorStateConfig.stall_frames`, `stall_delta_percent`, `health_window`, `min_detection_rate` from Task 1.
- Produces: `STALLED` state; `DoorState.detection_rate`; the rule that `UNKNOWN` yields `ha_state is None` (cover unavailable) while `degraded` does not.

- [ ] **Step 1: Write the failing tests**

- `test_stall_after_flat_frames` — enter `OPENING` via a directed command, then `stall_frames` (5) observations at `pct=30` with no change: `state == "STALLED"`, `ha_state == "open"`, `motion == "stalled"`.
- `test_stall_needs_movement_below_threshold` — while `OPENING`, observations that move by more than `stall_delta_percent` each frame do not stall.
- `test_detection_rate_below_minimum_degrades` — feed `health_window` (20) observations of which fewer than 60% are valid: `degraded is True`.
- `test_detection_rate_above_minimum_does_not_degrade` — 20 observations, 16 valid: `degraded is False`.
- `test_unknown_yields_no_ha_state` — `state == "UNKNOWN"` implies `ha_state is None`.
- `test_degraded_does_not_yield_none` — a degraded confirmed `CLOSED` keeps `ha_state == "closed"`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: FAIL.

- [ ] **Step 3: Implement stall and health**

Stall: while in a moving state, count consecutive frames whose position changed by `<= stall_delta_percent` from the previous valid position; at `stall_frames` enter `STALLED` with `ha_state="open"` and `motion="stalled"`.

Health: keep a bounded `deque` of the last `health_window` observations' validity; `detection_rate` is the valid fraction; below `min_detection_rate` set `degraded=True`. Degraded never changes `ha_state` to `None`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: PASS, 28 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/door_state.py tests/test_door_state.py
git commit -m "feat: add stall detection and camera health to the door state machine"
```

---

### Task 5: Calibration keys and config plumbing

**Files:**
- Modify: `backend/vision/detector.py` (`DEFAULT_CALIBRATION`, around lines 31-48)
- Modify: `backend/vision/door_state.py` (`DoorStateConfig.from_calibration`)
- Modify: `calibration.json`
- Test: `tests/test_door_state.py`

**Interfaces:**
- Consumes: `DoorStateConfig` from Task 1.
- Produces: `DoorStateConfig.from_calibration()` reading `calibration.json` keys; the eleven new keys present in `DEFAULT_CALIBRATION` and `calibration.json`.

- [ ] **Step 1: Write the failing test**

- `test_config_defaults_agree_with_calibration_defaults` — import `DEFAULT_CALIBRATION` from `backend.vision.detector` and `DoorStateConfig`; for every field of `DoorStateConfig`, assert `DEFAULT_CALIBRATION[key] == getattr(DoorStateConfig(), key)`. This test fails on import if `paho` is missing — guard it with `unittest.skipIf` on an `importlib.util.find_spec("cv2")` check is *not* needed (cv2 is present); instead skip when `DEFAULT_CALIBRATION` cannot be imported, and note why.
- `test_from_calibration_overrides_defaults` — `DoorStateConfig.from_calibration({"confirm_closed_frames": 7})` gives `confirm_closed_frames == 7` and every other field at its default.
- `test_from_calibration_with_empty_mapping_uses_defaults` — `from_calibration({})` equals `DoorStateConfig()`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: FAIL — `from_calibration` is not implemented and the keys are absent.

- [ ] **Step 3: Implement**

Add the eleven keys to `DEFAULT_CALIBRATION` in `detector.py` with the exact values from the spec's "Configuration additions" section, plus `motion_deadband_percent: 1`. Add the same keys to `calibration.json`. Implement `from_calibration` to read each key with `calib.get(key, default)`.

- [ ] **Step 4: Run the test to verify it passes**

Run: `python3 -m unittest tests.test_door_state -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/detector.py backend/vision/door_state.py calibration.json tests/test_door_state.py
git commit -m "feat: expose door state tunables through calibration.json"
```

---

### Task 6: Detector — centre-y datum and plausibility gate

**Files:**
- Modify: `backend/vision/detector.py`
- Test: `tests/test_detector.py`

**Interfaces:**
- Consumes: nothing from Tasks 1–5 at runtime, but the `Observation.valid` contract from Task 1 is what this produces.
- Produces:
  - `check_plausibility(detection: Dict[str, Any], calib: Mapping[str, Any], scale_x: float, scale_y: float) -> Tuple[bool, Optional[str]]` — pure function, no image I/O. Returns `(False, "out_of_travel" | "outside_door_frame" | "implausible_size" | "degenerate_calibration")` or `(True, None)`.
  - `detect_garage_status()` gains return keys `valid: bool`, `rejection_reason: Optional[str]`, `datum_y: Optional[int]`.

- [ ] **Step 1: Write the failing tests**

`check_plausibility` takes plain dicts, so no images are needed. Build a calibration fixture mirroring `calibration.json` (`y_closed: 453`, `y_open: 180`, `door_frame_left: 522`, `door_frame_right: 1546`, reference resolution `[2304, 1296]`) and a detection dict with `datum_y` and `box`.

- `test_detection_within_travel_is_valid` — `datum_y=300` → `(True, None)`.
- `test_detection_below_closed_is_out_of_travel` — `datum_y=500` (below `y_closed=453`, beyond the 15% margin) → `(False, "out_of_travel")`.
- `test_detection_above_open_is_out_of_travel` — `datum_y=100` → `(False, "out_of_travel")`.
- `test_detection_outside_door_frame_is_rejected` — box centred at x=100 → `(False, "outside_door_frame")`.
- `test_implausible_marker_width_is_rejected` — with `marker_width_px: 100` in calibration, a detection box 200 wide → `(False, "implausible_size")`.
- `test_missing_marker_width_skips_size_check` — no `marker_width_px` key → the size check is skipped, not failed.
- `test_degenerate_calibration_is_rejected` — `y_closed == y_open` → `(False, "degenerate_calibration")` for any detection. This is Review Focus item 2.
- `test_aruco_and_template_datums_agree` — a unit test on the datum conversion asserting both paths yield centre-y, i.e. a template match at top edge `y` with height `h` converts to `y + h // 2`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_detector -v`
Expected: FAIL — `check_plausibility` does not exist.

- [ ] **Step 3: Implement**

Add `check_plausibility` as a pure function. Margin is `y_plausibility_margin_ratio * (y_closed - y_open)` scaled by `scale_y`. Wire it into `detect_garage_status()` so a rejected detection sets `valid=False`, `rejection_reason`, and leaves `open_percent` unchanged for now (Task 8 makes it `None`). Convert the ArUco branch to report centre-y explicitly as `datum_y`; note the template branch still uses the top edge and is deleted in Task 7.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_detector -v`
Expected: PASS, 8 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/detector.py tests/test_detector.py
git commit -m "feat: reject implausible detections and unify the position datum"
```

---

### Task 7: Delete the dead template path

**Files:**
- Modify: `backend/vision/detector.py`
- Test: `tests/test_detector.py`

**Interfaces:**
- Consumes: Task 6's `datum_y`.
- Produces: removal of `get_prescaled_bank`, `_PRESCALED_BANK`, `_TEMPLATE_CACHE`, `get_cached_template`, `verify_tag_color`, and the template branch of `detect_garage_status()`.

- [ ] **Step 1: Write the failing test**

- `test_dead_template_path_is_gone` — assert `not hasattr(detector, "get_prescaled_bank")`, and the same for `get_cached_template`, `verify_tag_color`, `_TEMPLATE_CACHE`, `_PRESCALED_BANK`.
- `test_detect_garage_status_still_returns_all_keys` — run `detect_garage_status` on `snapshots/ha_live.jpg` and assert the returned dict contains every documented key: `status`, `open_percent`, `is_closed`, `is_open`, `confidence`, `inference_ms`, `tag_detected`, `tracking_mode`, `y_pos`, `marker_box`, `annotated_path`, `lowlight`, `y_closed`, `y_open`, `tag_panel`, `valid`, `rejection_reason`, `datum_y`. Skip the test if the snapshot file is absent.

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.test_detector -v`
Expected: `test_dead_template_path_is_gone` FAILS (the names still exist).

- [ ] **Step 3: Delete**

Remove the five named symbols and the template branch. Update the module docstring to state plainly that ArUco marker #0 is the sole geometric detector. Also remove the now-unused `template_path` and `threshold` parameters from `detect_garage_status()` and from `main()`, including the `--template` and `--threshold` CLI flags — they configure code that no longer exists. Confirm with `grep -rn "template_path\|threshold=" backend/` that no caller still passes them.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_detector -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/detector.py tests/test_detector.py
git commit -m "refactor: delete the unreachable template matcher"
```

---

### Task 8: `open_percent = None` when invalid, and every caller

**Files:**
- Modify: `backend/vision/detector.py`
- Modify: `backend/state.py:216-218`
- Modify: `backend/web/web_dashboard.py:354`
- Modify: `backend/vision/snapshot.py:167`
- Modify: `backend/scripts/calibrate.py:99`
- Modify: `backend/mqtt/bridge.py:424`
- Test: `tests/test_detector.py`, `tests/test_state.py`

**Interfaces:**
- Consumes: `valid` and `rejection_reason` from Task 6.
- Produces: `detect_garage_status()` returns `open_percent=None` when `valid=False`. Every caller tolerates `None`.

- [ ] **Step 1: Write the failing tests**

- `test_invalid_detection_has_no_position` — a detection with `valid=False` returns `open_percent is None`, not `100`.
- `test_dashboard_state_survives_none_position` — `DashboardState.update({"valid": False, "open_percent": None, ...})` does not raise. This is the regression guard for `state.py:216`, where `int(detection.get("open_percent", self.open_percent))` raises `TypeError` on `None` rather than falling back.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_detector tests.test_state -v`
Expected: FAIL.

- [ ] **Step 3: Change the detector and every caller**

In `detect_garage_status()`, when `valid=False` set `open_percent=None`, `status="UNKNOWN"`, `is_closed=False`, `is_open=False`. Then update all five call sites to handle `None`: hold the previous value and mark staleness rather than propagating `None` into MQTT payloads. In `state.py`, replace the `int(...)` with an explicit `None` check. In `state.py:217-218`, drop the hardcoded `<= 3` / `>= 95` fallbacks in favour of the calibration deadbands.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_detector tests.test_state -v`
Expected: PASS. Note in the commit message that `tests/test_state.py` has two pre-existing `uvicorn` import errors unrelated to this change.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/detector.py backend/state.py backend/web/web_dashboard.py backend/vision/snapshot.py backend/scripts/calibrate.py backend/mqtt/bridge.py tests/test_detector.py tests/test_state.py
git commit -m "fix: report no position when the tag is not seen, instead of 100% open"
```

---

### Task 9: Position estimator

**Files:**
- Create: `backend/vision/position.py`
- Test: `tests/test_position.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `PositionEstimator(window: int = 5)` with `push(position_pct: Optional[float]) -> Optional[int]` returning the median of the valid window, and `reset() -> None`. Pure Python, no `cv2`.

The spec left this module's location to the builder; it lives in its own file rather than `detector.py` so the layer boundary stays clean and the tests need no OpenCV.

- [ ] **Step 1: Write the failing tests**

- `test_median_rejects_single_outlier` — push `0, 0, 50, 0, 0` → returns `0`.
- `test_window_is_bounded` — after pushing 10 values the internal window holds at most `window` entries.
- `test_invalid_position_is_not_stored` — pushing `None` does not enter the window and does not clear it.
- `test_reset_clears_history` — after `reset()`, a single push of `50` returns `50`.
- `test_empty_estimator_returns_none` — a fresh estimator returns `None`.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_position -v`
Expected: ERROR — module does not exist.

- [ ] **Step 3: Implement**

Create `backend/vision/position.py` using `collections.deque(maxlen=window)` and `statistics.median`.

- [ ] **Step 4: Run the tests to verify they pass**

Run: `python3 -m unittest tests.test_position -v`
Expected: PASS, 5 tests.

- [ ] **Step 5: Commit**

```bash
git add backend/vision/position.py tests/test_position.py
git commit -m "feat: add median-window position estimator"
```

---

### Task 10: Bridge integration

**Files:**
- Modify: `backend/mqtt/bridge.py` (`__init__` around line 92, `_poll_loop` around lines 400-530)
- Modify: `backend/mqtt/calibration.py` (drop the `smoother` parameter)
- Modify: `backend/web/web_dashboard.py:26,37`
- Test: `tests/test_bridge_controls.py`

**Interfaces:**
- Consumes: `DoorStateMachine`, `DoorStateConfig.from_calibration`, `Observation`, `Command` (Tasks 1–5); `PositionEstimator` (Task 9); `valid`/`rejection_reason` (Task 6).
- Produces: `HomeAssistantMQTTBridge` owning a `DoorStateMachine` and a `PositionEstimator` instead of a `DetectionSmoother`.

- [ ] **Step 1: Write the failing tests**

`tests/test_bridge_controls.py` already has a `FakeMQTTClient`. Add:

- `test_bridge_uses_monotonic_clock` — assert the `now` passed into `Observation` comes from `time.monotonic`, e.g. by patching `time.monotonic` and asserting the recorded value. Review Focus item 5.
- `test_resolution_change_resets_position_history` — feeding observations across a change in image resolution clears the estimator so no spurious jump is published. Review Focus item 1.
- `test_no_detection_smoother_attribute` — `not hasattr(bridge, "_smoother")`.
- `test_status_disabled_still_overrides` — with `GLOBAL_STATE.status_disabled` set, the published `ha_state` is `"closed"` and position `0` regardless of what the state machine returned. The spec preserves this override and applies it after the state machine; this pins that ordering.

- [ ] **Step 2: Run the tests to verify they fail**

Run: `python3 -m unittest tests.test_bridge_controls -v`
Expected: ERROR — `paho` is not installed in this environment. Record that, and rely on Step 4's inspection plus the pure-logic tests.

- [ ] **Step 3: Integrate**

Replace the ~90-line inline hysteresis block in `_poll_loop` with: build an `Observation` from the detection, push the position through `PositionEstimator`, call `state_machine.update(observation, command)`, and publish the resulting `DoorState`. Remove `DetectionSmoother` from `bridge.py`, `calibration.py` (both handlers take a `smoother` argument — drop it and its two call sites at `bridge.py:249,254`) and `web_dashboard.py`. Read deadbands from `DoorStateConfig.from_calibration(load_calibration())`. Pass `time.monotonic()` as `now`.

- [ ] **Step 4: Verify by inspection**

Run: `python3 -c "import ast,sys; [ast.parse(open(f).read(), f) for f in ['backend/mqtt/bridge.py','backend/mqtt/calibration.py','backend/web/web_dashboard.py']]; print('syntax ok')"`
Expected: `syntax ok`. Then `grep -rn "DetectionSmoother\|_smoother" backend/` must return nothing, and `grep -n "pct <= 3\|pct >= 95\|<= 3\b\|>= 95\b" backend/mqtt/bridge.py backend/state.py` must return nothing.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/bridge.py backend/mqtt/calibration.py backend/web/web_dashboard.py tests/test_bridge_controls.py
git commit -m "refactor: let the door state machine decide, not the poll loop"
```

---

### Task 11: Discovery — cover availability and diagnostics sensor

**Files:**
- Modify: `backend/mqtt/config.py`
- Modify: `backend/mqtt/discovery.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Consumes: `DoorState.ha_state` being `None` for `UNKNOWN` (Task 4).
- Produces: `DOOR_AVAILABILITY_TOPIC = "garage_camera/door/availability"` in `config.py`; `sensor.garage_camera_diagnostics` in `discovery.py`.

- [ ] **Step 1: Write the failing test**

- `test_door_availability_topic_is_cover_scoped` — `config.DOOR_AVAILABILITY_TOPIC == "garage_camera/door/availability"` and it differs from `config.AVAILABILITY_TOPIC`.

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.test_config -v`
Expected: FAIL — `AttributeError`.

- [ ] **Step 3: Implement**

Add `DOOR_AVAILABILITY_TOPIC` to `config.py`. In `discovery.py`, change the cover config's `availability_topic` to the new topic, leaving every other entity on `AVAILABILITY_TOPIC`. Add a diagnostics sensor entity publishing `DoorState` health fields (`door_state`, `stale`, `degraded`, `fault`, `detection_rate`, `last_confirmed_at`) as JSON attributes. In `bridge.py`, publish `DOOR_AVAILABILITY_TOPIC` as `"online"` normally and `"offline"` when `ha_state is None`.

- [ ] **Step 4: Run the test to verify it passes**

Run: `python3 -m unittest tests.test_config -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/config.py backend/mqtt/discovery.py backend/mqtt/bridge.py tests/test_config.py
git commit -m "feat: cover-scoped availability and a diagnostics sensor"
```

---

### Task 12: Record marker width at calibration

**Files:**
- Modify: `backend/scripts/calibrate.py`
- Modify: `backend/mqtt/calibration.py`
- Test: `tests/test_detector.py`

**Interfaces:**
- Consumes: the `implausible_size` check from Task 6, which reads `marker_width_px`.
- Produces: `marker_width_px` written to `calibration.json` by both calibration paths.

- [ ] **Step 1: Write the failing test**

- `test_calibrate_closed_records_marker_width` — assert the `updates` dict built by `calibrate_closed` contains `marker_width_px` equal to the detected marker's width. Drive it with a fake client and a monkeypatched `take_snapshot`/`find_aruco_marker`, or assert on the dict construction directly if faking the full handler is impractical.

- [ ] **Step 2: Run the test to verify it fails**

Run: `python3 -m unittest tests.test_detector -v`
Expected: FAIL.

- [ ] **Step 3: Implement**

Add `"marker_width_px": tag_w` to the `updates` dict in `calibrate_closed` (`backend/mqtt/calibration.py`), and record the marker width in `backend/scripts/calibrate.py` wherever it sets `y_closed`. Both paths that set `y_closed` must record it, so the size check has a reference.

- [ ] **Step 4: Run the test to verify it passes**

Run: `python3 -m unittest tests.test_detector -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/scripts/calibrate.py backend/mqtt/calibration.py tests/test_detector.py
git commit -m "feat: record marker width during calibration for size plausibility"
```