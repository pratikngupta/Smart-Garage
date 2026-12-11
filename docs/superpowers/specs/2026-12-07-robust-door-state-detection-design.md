# Robust garage door state detection

**Date:** 2026-12-07
**Status:** Decisions settled with the owner 2026-12-07; awaiting sign-off
**Scope:** `backend/vision/detector.py`, new `backend/vision/door_state.py`, `backend/mqtt/bridge.py`, `backend/mqtt/discovery.py`, `calibration.json`, `tests/`

---

## Intent and why

The owner wants the door state this system reports in Home Assistant to be as
trustworthy as a commercial myQ opener or a paid camera solution: it should
never say "closed" when the door is open, never say "open" because the camera
blinked, and should tell you when it cannot tell.

Today it cannot make that promise. The dominant failure is structural, not a
tuning problem:

1. **There is exactly one sensor and no fallback.** `DEFAULT_TEMPLATE_PATH`
   points at `templates/closed_tag.png`, which does not exist in the repo or on
   disk. `get_prescaled_bank()` therefore returns an empty list, the template
   matching loop never executes, `best_score` stays `-1.0`, and `tag_detected`
   is always `False` whenever ArUco marker #0 is missed. The multi-scale
   template matcher and `verify_tag_color()` are vestigial code from before the
   migration to ArUco. They look like a fallback and are not one.
2. **A miss is reported as "100% open."** In `detect_garage_status()`, when the
   tag is not detected the function sets `open_percent = 100`.
   `DetectionSmoother` holds the last good reading for 4 frames, then *accepts*
   the miss. So a dark frame, motion blur, a spider web, a lens drip, or a
   camera restart produces a confident `OPEN` in Home Assistant.
3. **Two inconsistent position datums.** ArUco reports the marker's `center_y`;
   the template path reports the match region's *top* edge (`candidate_box[1]`).
   At the reference resolution the marker is ~38px tall against 273px of travel
   (`y_closed` 453, `y_open` 180), so switching between the two paths steps the
   reported position by roughly 7%.
4. **Thresholds are duplicated and out of sync.** `calibration.json` carries
   `closed_deadband_percent: 3` and `open_deadband_percent: 95`, but
   `bridge.py` hardcodes `pct <= 3` and `pct >= 95` in its hysteresis block.
   Recalibrating moves the detector's labels and not the state Home Assistant
   sees.
5. **Confidence is uncalibrated.** The template score is a maximum over roughly
   ten template/scale combinations compared against a fixed `0.65`. A maximum
   over N candidates is biased upward, so the threshold does not mean what it
   looks like it means. The `threshold` parameter is effectively dead: anything
   at or above `0.55` is accepted by the third branch regardless.
6. **No plausibility check.** A detection anywhere in the corridor becomes a
   position. A marker read below `y_closed`, outside the door frame, or at an
   impossible apparent size is accepted and clipped silently.
7. **No tests touch any of this.** `tests/` covers bridge controls, state,
   config, CLI and lazy-web only.

Point 2 is the one that matters most at 11pm. The rest make it more or less
likely.

### Why myQ is stable, and what that implies

myQ does not infer door position from pixels. It counts motor revolutions and
reads limit switches, so it knows the position mechanically and has no
"cannot tell" case. A camera-only system cannot match that by tuning thresholds.
It can do two things myQ-shaped systems do well:

- **Never assert a state it cannot support**, and say so when it cannot tell.
- **Fuse the picture with what it commanded.** When the bridge asks the opener
  to move, the system has independent knowledge that the door is moving, and can
  use that to disambiguate a bad frame instead of guessing.

This design does both. It does not add hardware ground truth (see Approach C).

---

## Goals

- The published HA state is never contradicted by evidence the system already
  has. In particular: a detection miss must not produce `open`.
- Terminal states (`CLOSED`, `OPEN`) require corroborating evidence; mid-travel
  states may be entered quickly.
- One position datum, one set of thresholds, both driven by `calibration.json`.
- Detections that are geometrically implausible are rejected and the rejection
  is recorded, not clipped into a plausible-looking number.
- The system reports its own health: stale, degraded, faulted.
- Every state transition is covered by a test that runs without a camera.

## Non-goals

- No hardware sensors, no contact switch, no motor-current sensing.
- No change to existing MQTT topic names or HA discovery entity ids. Existing HA
  configuration must keep working without re-onboarding. One *addition* is
  allowed: a cover-specific availability topic (see Layer 4). Adding a key to an
  existing retained discovery config updates the entity in place and does not
  re-onboard it.
- No change to the polling cadence model (idle/moving intervals, wake event).
- No rewrite of ArUco detection itself — the detector parameters, the
  low-light path and the CLAHE/gamma preprocessing stay as they are.
- No new third-party dependencies. `opencv-python`, `numpy`, `paho-mqtt` only.

## Anti-goals

- Not optimizing the dashboard for how confident it looks. A system that says
  "I don't know" is a success here, not a regression.
- Not adding a Kalman filter or optical flow. See Approach A/B discussion.
- Not making the template matcher work. See the deletion decision below.

---

## Constraints

- Runs in the existing Docker container on the same host; per-frame inference
  budget is unchanged. No new full-frame operations.
- Python 3, OpenCV, NumPy. The state machine must be pure Python with no
  OpenCV import so it can be tested exhaustively without images.
- Must stay deterministic given the same input sequence.
- `calibration.json` is user-editable at runtime and reloaded on mtime change;
  new keys must have defaults in `DEFAULT_CALIBRATION` so an existing file keeps
  loading.

---

## Approaches considered

### A. Harden the detector in place

Fix the datum bug, unify the thresholds, add plausibility rejection, replace the
fixed template score with a margin test, require consecutive agreeing frames
before asserting a terminal state. No new signals, no new module.

**Trade-off:** removes the false-positive and jitter paths cheaply, but leaves
"no tag means open" standing. That assumption is the single worst behaviour in
the system, and A does not touch it. Rejected as a stopping point; kept as the
first layer of B.

### B. Evidence-based state machine with intent fusion  ← chosen

Everything in A, plus a real door-state machine driven by accumulated evidence
rather than last-frame-wins, fused with the command channel and the camera
health signal. A miss degrades the reading; it never fabricates a position.

**Trade-off:** more code, and a new module to reason about. Worth it because it
is the only option where the system can be honest, and honesty is what the owner
asked for. This is also the software ceiling; C is a small addition on top once
the state machine exists.

### C. B plus a magnetic door contact sensor

A ~$10 reed switch becomes the authority for open/closed; vision supplies the
percentage and the motion. Genuine myQ parity, arguably better since the
percentage survives.

**Trade-off:** requires hardware and an HA integration. **Deferred** — the owner
chose A and B. The state machine is designed so that an external ground-truth
input is one more evidence source, not a rewrite.

---

## The design

Four layers, each independently testable. Data flows one way:
frame → detection → position → state → publication.

```text
snapshot ──► detect_garage_status()   layer 1: is this detection valid?
                    │  Detection(valid, y, pct, confidence, reason)
                    ▼
             PositionEstimator()      layer 2: filtered position
                    │
                    ▼
             DoorStateMachine()       layer 3: evidence + intent → DoorState
                    │
                    ▼
             bridge publish           layer 4: MQTT + HA surface
```

### Layer 1 — detection validity (`detector.py`)

`detect_garage_status()` keeps its signature and its return keys, but the
decision it makes changes.

- **One datum.** Every detection reports the marker's **centre** y. (The template
  path used the match region's top edge; it is being deleted below, so centre-y
  becomes the single datum with nothing to reconcile against.)
- **Delete the dead template path.** Remove `get_prescaled_bank()`,
  `_TEMPLATE_CACHE`, `get_cached_template()`, `verify_tag_color()` and the
  template branch of `detect_garage_status()`. Rationale: the code cannot run
  (no template file exists), it is untestable, and a fallback that silently does
  nothing is worse than no fallback — it will be trusted by whoever reads it
  next. ArUco becomes the single geometric detector, stated plainly in the
  module docstring.
  **Owner decision, 2026-12-07: delete it.** The printed green CLOSED tag is not
  being restored. If a second opinion is ever wanted it returns as its own piece
  of work with a real template image, not as revived dead code.
- **Plausibility gate.** A detection is valid only if all hold:
  - `y_open - margin ≤ centre_y ≤ y_closed + margin`, where
    `margin = y_plausibility_margin_ratio × travel_px` (default `0.15`);
  - the marker's bounding box lies inside the door frame x-range
    (`door_frame_left`/`door_frame_right`, scaled);
  - the marker's apparent width is within `marker_size_tolerance` (default
    `0.35`, i.e. ±35%) of the width recorded at calibration time. Calibration
    stores `marker_width_px` when it captures a good frame; if absent, the size
    check is skipped rather than guessed at.
  A rejected detection returns `valid=False` with a `rejection_reason` string
  (`"out_of_travel"`, `"outside_door_frame"`, `"implausible_size"`). It is
  counted as a miss by layer 3 and logged, never clipped into a number.
- **Honest reporting.** `tag_detected` stays for compatibility and means
  "a valid detection occurred". New keys: `valid`, `rejection_reason`,
  `datum_y`.
- **No position when invalid.** When `valid=False`, `open_percent` is `None`,
  not `100`. This is the change that removes the worst behaviour and the one most
  likely to break a caller. Every reader is updated in the same commit:
  `bridge.py:424`, `web_dashboard.py:354`, `snapshot.py:167`,
  `scripts/calibrate.py:99`, and `state.py:216` — the last being the dangerous
  one, since `int(detection.get("open_percent", ...))` raises `TypeError` on
  `None` rather than falling back.

### Layer 2 — position estimation (`detector.py`)

A `PositionEstimator` holding a bounded window (default 5) of valid positions.
Published position is the **median of the window**, which rejects single-frame
outliers without smoothing away real motion.

No Kalman filter and no optical flow. At 0.8s moving / 3s idle polling, with a
door that takes 10–15s to travel, a velocity model would add tuning surface and
test burden for no measurable gain. Median-of-window is my call; the owner did
not ask for a specific filter.

The estimator exposes `reset()` and is cleared on a camera error, matching what
`DetectionSmoother.reset()` does today.

`DetectionSmoother` is **removed**. Its job — hold the last good reading across
misses — moves into the state machine, where it is expressed as evidence rather
than as a dict-copy hack that republishes a stale `y_pos` under a fresh
timestamp.

### Layer 3 — the state machine (new `backend/vision/door_state.py`)

Pure Python, no OpenCV, no MQTT. One method:

```python
DoorStateMachine(config).update(observation) -> DoorState
```

where `observation` carries `valid: bool`, `position_pct: float | None`,
`camera_ok: bool`, `now: float`, and `command: Command | None`.

**States:** `CLOSED`, `OPENING`, `OPEN`, `CLOSING`, `STALLED`, `UNKNOWN`, `FAULT`.

**Terminal confirmation.** `CLOSED` requires `confirm_closed_frames` (default 3)
consecutive *valid* frames at or below `closed_deadband_percent`. `OPEN` requires
`confirm_open_frames` (default 2) consecutive valid frames at or above
`open_deadband_percent`. Mid-travel states are entered on a single frame that
shows movement beyond the deadband. Asymmetry is deliberate: `OPEN` is cheaper
to confirm because a door at the ceiling is unambiguous, while a false `CLOSED`
is the expensive error.

**Misses degrade, they do not fabricate.** A miss (invalid detection or camera
error) increments `miss_count`:

| miss_count | behaviour |
|---|---|
| `< miss_hold_frames` (4) | hold the current state, mark `stale=True` |
| `≥ miss_hold_frames`, with a confirmed terminal state | keep that state, mark `degraded=True` |
| `≥ miss_hold_frames`, with no confirmed state | go to `UNKNOWN` |

The system never invents a position it did not see. `UNKNOWN` maps to
Home Assistant `unavailable` through a **cover-specific** availability topic, so
the motion sensors, camera entity and scan button stay online — see Layer 4.

**Intent fusion.** The command channel carries two different kinds of intent and
the machine must not conflate them:

- **Directed commands** arrive on `COMMAND_TOPIC` from the HA cover entity, which
  publishes explicit `OPEN` / `CLOSE` / `STOP` (`payload_open` / `payload_close`
  / `payload_stop` in the discovery config). These carry a known direction.
- **Toggle notifications** arrive on `TRIGGER_TOPIC` and the web dashboard
  trigger. The bridge presses a physical button through HA, so these carry *no*
  direction; the expected direction is inferred from the state believed at
  notification time (believed `CLOSED` → expect `OPENING`).

`Command` therefore carries an optional `direction`. Directed commands use it as
given. Toggle notifications infer it. `STOP` cancels the command window entirely
and returns the machine to vision-only evidence. When a toggle notification
arrives and no direction is inferable (state is `UNKNOWN` or `FAULT`), the
machine records the command with `direction=None` and relies on vision alone —
it does not guess.

During the expected travel window:

- Vision corroborates movement in the expected direction → normal transition.
- Vision misses during the window → **hold the moving state**, extend the window
  up to `travel_timeout_sec` (default 45). A miss during a commanded move is
  evidence the door is still moving, not evidence it arrived.
- Position reaches the opposite terminal and confirms → clear the command.
- No corroboration within `travel_timeout_sec` → `FAULT` with reason
  `"commanded_move_not_observed"`. The last confirmed state stays published for
  HA; the fault is raised on the diagnostic sensor.

This replaces the current `commanded_until = time.time() + 5.0` guess with a
window bounded by what the door can physically do.

**A command asserts an expectation, not a confirmation.** On command the machine
enters `OPENING`/`CLOSING` immediately, preserving today's behaviour where HA
shows motion during motor startup delay instead of snapping back to `closed`.
The distinction is tracked explicitly: the state carries `confirmed=False` until
vision corroborates it, and the `motion` attribute reads `opening (expected)`
versus `opening (observed)`. If corroboration never arrives the state goes to
`FAULT` rather than silently confirming itself. This keeps the current UI
behaviour without manufacturing confidence.

**Leaving `FAULT`.** A fault clears on either of: a new command (which restarts
the travel window), or a confirmed terminal state. It does not clear on a single
valid mid-travel frame, and it never clears on a restart of the process alone —
`FAULT` is not persisted, so a restart clears it, which is acceptable because the
diagnostics sensor is the alerting surface and an operator who restarts the
bridge has acknowledged it.

**Stall.** A moving state whose position changes by less than
`stall_delta_percent` (default 1) for `stall_frames` (default 5) consecutive
frames goes to `STALLED`.

`STALLED` publishes HA state `open`. Rationale: a door that stopped mid-travel
is not closed, and the dangerous false comfort is "closed" when it is not. The
`motion` attribute reads `stalled` and the diagnostic sensor raises.
**Owner decision, 2026-12-07: `open` confirmed.**

**Camera health.** A rolling detection rate over the last `health_window` (20)
observations. Below `min_detection_rate` (default 0.6) the machine sets
`degraded=True`. Degraded does *not* take anything unavailable — the bridge is
alive and the camera feed is still worth having. Health is reported on the
dedicated diagnostic sensor instead. Only `UNKNOWN` takes the cover unavailable.

**Output.** `DoorState` is a frozen dataclass: `state`, `ha_state`,
`position_pct`, `motion`, `stale`, `degraded`, `fault`, `last_confirmed_at`,
`detection_rate`, `reason`. The bridge publishes it and nothing else decides.

### Layer 4 — bridge and HA surface (`bridge.py`, `discovery.py`)

- The ~90-line inline hysteresis block in `_poll_loop` is replaced by a call to
  the state machine. The bridge stops making state decisions.
- Deadbands come from `calibration.json`, not literals. Note there are currently
  **three** copies of the 3/95 pair: `detector.py` reads calibration correctly,
  `bridge.py` hardcodes them, and `state.py:217-218` hardcodes them again in its
  `is_closed`/`is_open` fallbacks. All three collapse to one source.
- **New topic `garage_camera/door/availability`**, wired only into the cover's
  discovery config, replacing the shared `AVAILABILITY_TOPIC` *for the cover
  alone*. Reason: `UNKNOWN` must make the cover unavailable, but the shared topic
  is also wired into the position, confidence, inference, camera, scan and motion
  entities — flipping it would take the camera feed and the scan button offline
  at exactly the moment the owner wants them. The shared topic keeps its current
  meaning (is the bridge process alive). Adding this key to the retained cover
  config updates the entity in place; no re-onboarding.
- Published topics are otherwise unchanged. Attributes gain: `door_state`,
  `stale`, `degraded`, `fault`, `confirmed`, `last_confirmed_at`,
  `detection_rate`, `confirm_frames`.
- **Startup.** The machine boots to `UNKNOWN`, so the cover shows `unavailable`
  until the first confirmed terminal state — roughly 9s at idle polling, less in
  fast mode. Today it boots optimistically to `closed`. Showing `unavailable`
  briefly is the honest behaviour and is consistent with the rest of the design;
  it is a visible change on every restart and is called out here for that reason.
- New discovery entity: `sensor.garage_camera_diagnostics` — a JSON attribute
  sensor carrying health, fault and detection rate, so an HA automation can
  alert on "camera cannot see the tag" instead of discovering it by walking to
  the garage.
- `status_disabled` keeps its current override behaviour (force `closed`,
  position 0) and is applied after the state machine, unchanged.

### Measurement — replay harness

Two suites, because images and state transitions have different costs.

1. **State machine tests** (`tests/test_door_state.py`), no images. Scripted
   lists of observations asserting the emitted state sequence. Covers: normal
   open, normal close, repeated misses from each terminal, miss during a
   commanded move, commanded move never observed, stall mid-travel, reversal
   mid-travel, startup with no history, `status_disabled`, camera error gaps,
   and the plausibility-rejection path. This is where exhaustive coverage lives.
2. **Detector tests** (`tests/test_detector.py`), real images. Runs the current
   snapshots through `detect_garage_status()` and asserts validity and datum:
   the closed frame yields a valid detection near `y_closed`, a frame with no
   marker yields `valid=False` and `open_percent is None`. Small and slow; it
   guards the image-facing layer, not the logic.

A recorded-sequence replay tool is out of scope until there are recorded
sequences; the repo has six snapshots and no labelled runs.

### Configuration additions

New keys in `DEFAULT_CALIBRATION`, all with defaults so existing
`calibration.json` files load unchanged:

```yaml
confirm_closed_frames: 3
confirm_open_frames: 2
miss_hold_frames: 4
travel_timeout_sec: 45
stall_frames: 5
stall_delta_percent: 1
position_window: 5
y_plausibility_margin_ratio: 0.15
marker_size_tolerance: 0.35
health_window: 20
min_detection_rate: 0.6
```

`calibrate.py` additionally records `marker_width_px` from the frame it uses to
set `y_closed`, enabling the size plausibility check.

---

## Size

Medium-to-large. Roughly: one new module (~250 lines with tests), a net
deletion in `detector.py` (the template path is larger than the plausibility
gate being added), a substantial simplification of `bridge.py`, one new discovery
entity, and two new test files. Four commits, each independently shippable:

1. Replay harness and failing tests that pin today's wrong behaviour.
2. Layer 1 + 2 (detector validity, datum fix, template deletion, position filter).
3. Layer 3 (state machine) and Layer 4 (bridge integration, discovery entity).
4. Calibration keys, `calibrate.py` marker width, docs.

---

## Left to the builder

- Exact internal structure of `DoorStateMachine` (table-driven vs. explicit
  transitions) as long as the observable behaviour matches and is tested.
- Where the `PositionEstimator` lives — `detector.py` or alongside the state
  machine — as long as layer boundaries stay clean.
- Log message wording and levels.
- Whether `DetectionSmoother` is deleted outright or kept as a thin deprecated
  shim. It has three consumers, all updated here: `bridge.py`,
  `mqtt/calibration.py` (passed in by the bridge), and `web_dashboard.py:37`
  (module-level `_SMOOTHER`).