# Backend Resilience Hardening — Design

**Date:** 2026-12-16
**Branch:** `fix/improvement`
**Status:** Builder-checked and revised — pending approval
**Scope:** Whole backend — MQTT bridge, vision, calibration, web layers

## Intent and why

The garage-camera backend is a production service: it polls a camera, detects
the door position from an ArUco marker, and publishes state to Home Assistant
over MQTT, with an optional FastAPI/React web dashboard.

The core detection logic — the door state machine
(`backend/vision/door_state.py`) and the median-window position estimator
(`backend/vision/position.py`) — was just hardened over a 12-task effort and is
sound. It is **out of scope** here.

The instability lives in the integration layer around that core. Reading the
code end to end surfaced concrete defects:

- **Commands can be lost.** The MQTT callback thread writes
  `_pending_command` (`bridge.py:473-514`); the tracking thread reads-then-clears
  it with no lock (`bridge.py:610-611`). A command landing in that window
  vanishes.
- **The MQTT callback thread blocks.** The HA button press (a synchronous 5s
  HTTP call) and both calibration handlers (a 5s snapshot + image decode +
  detection) run inline on paho's network thread, so motion messages and other
  commands queue behind them.
- **Calibration persistence is not atomic.** `save_calibration`
  (`detector.py:91`) truncates-then-writes `calibration.json`. A reader mid-write
  sees truncated JSON, and `load_calibration` silently falls back to
  `DEFAULT_CALIBRATION` — the system measures the door against the wrong ruler
  with no signal.
- **Calibration fabricates a baseline.** `calibrate_open` (`calibration.py:87`)
  invents `y_open = max(180, y_closed - 550)` when the marker is not visible,
  and hardcodes the image height as `1296.0` for the corridor ratio.
- **Camera health never reaches the state machine.** `_track_frame` hardcodes
  `camera_ok=True` (`bridge.py:616`), so the health window and detection-rate
  cannot see a dead camera. A documented leftover from the last fix round.
- **The tracking loop and calibration race on one snapshot file.** Both write
  `snapshots/ha_live.jpg` (`bridge.py` run loop and `calibration.py`).
- **`take_snapshot` writes non-image bodies to disk** with only a warning — the
  JPEG magic-byte check does not gate the write (`snapshot.py`).
- **The web dashboard duplicates calibration inline.** `web_dashboard.py`
  reimplements the capture logic instead of importing `calibration.py`, so it
  carries the same defects: `capture_open_endpoint` fabricates
  `y_open = max(180, y_closed - 550)` and hardcodes `1296.0` (lines 257, 265),
  its capture endpoints and `/api/scan` write `ha_live.jpg` (racing the tracking
  loop), and `/api/trigger` does a blocking 5s HA `requests.post` on the server
  thread. The React frontend does not call the capture endpoints, but they
  remain reachable and tested.

This work builds a small shared resilience layer and migrates these call sites
onto it, so transient failures degrade gracefully instead of losing commands,
fabricating state, or blocking the broker connection.

## Goals

- No silent command loss: a thread-safe, race-free command handoff.
- A responsive MQTT callback thread: blocking work moves off it.
- Atomic, fail-loud calibration persistence: never silently measure against the
  wrong ruler.
- Bounded retry/backoff for transient external calls (HA API, calibration
  snapshot).
- Camera health visible to the state machine: `camera_ok` reflects reality.
- No fabricated calibration: `calibrate_open` fails cleanly instead of
  inventing a baseline.
- A test suite that runs: rebuild the broken venv.

## Non-goals

- Rewriting the door state machine or position estimator.
- Changing MQTT topic vocabulary or HA discovery payloads (HA automations
  depend on them).
- Frontend / React dashboard changes.
- Changing the `SNAPSHOT_FAILURE_LIMIT` cover-availability policy (deliberate
  design, pinned by tests).

## Anti-goals

- Silently fabricating positions, states, or calibration (violates the
  codebase's "never invent" principle).
- Swallowing exceptions without a loud report.
- Adding heavy third-party dependencies.
- Over-abstracting: the resilience layer stays small and pure-Python.

## Constraints

- **Pure-Python core.** `door_state.py` and `position.py` must not import
  cv2/numpy/MQTT. The new resilience helpers are pure Python (json, os,
  threading, time) and stay that way, so they are testable without images or a
  broker.
- **Test discipline.** The suite is `unittest` (not pytest) with pinned tests
  and mutation checks. Behavior changes require updating pinned expectations
  explicitly (as the last round did), never silently.
- **Test environment.** cv2/paho/requests may be absent; tests currently rely
  on stubs (`PYTHONPATH=/tmp/stubs`, which no longer exists). Rebuilding the
  venv with real dependencies should resolve the stub-dependent import errors.
- **Conventions.** Loud stderr reporting, careful "why" comments, minimal diffs.
  Match the existing style.

## Approach

Two ways were considered:

- **A — Targeted defect fixes.** Fix each located defect with a pinning test; no
  new abstractions. Minimal diffs, but no coherent reusable layer, and the same
  resilience logic would be re-implemented ad hoc at each site.
- **B — Shared resilience infrastructure.** Build small shared helpers first
  (atomic persistence, command mailbox, off-thread runner, retry/backoff), then
  migrate every call site onto them.

**Chosen: B.** The user wants a coherent end state and accepts the larger diff
and more churn on tested code. Tradeoff accepted: a bigger change in exchange
for a reusable resilience layer and consistent error handling across the
backend.

Dropped: an audit-then-fix pass (redundant given the scoped concerns, which the
defect list above already covers); and a "fix only the four helpers" reading
that would leave the camera-health and calibration defects unaddressed.

## The shared resilience layer

A new package `backend/resilience/` (pure Python). Exact file layout and naming
are the builder's call within these responsibilities.

### 1. `persistence` — atomic, fail-loud JSON

- `write_json_atomic(path, data)`: write to a temp file in the same directory,
  then `os.replace()` (atomic on POSIX). Callers never see a half-written file.
- A read path that distinguishes **file missing** (→ use defaults, correct for a
  first run) from **file present but corrupt/unparseable** (→ keep the
  last-known-good value if one exists, else defaults, and report loudly to
  stderr). It must never silently return defaults when a previously-good file
  exists.
- **Decision (user):** last-known-good is **in-memory only** (the detector's
  existing cache). Atomic writes mean a partial file can no longer occur, so the
  remaining corruption vectors are hand-edits and disk damage; a persisted
  `.bak` backup was considered and set aside as extra machinery for a rare
  case. A restart against a corrupt file falls back to defaults with a loud
  error.
- `detector.load_calibration` / `save_calibration` delegate to this. The mtime
  cache stays in detector (it owns the cache); persistence provides the
  primitives. `calibration.py` and `web_dashboard.py` benefit automatically
  because they already call detector's functions.

### 2. `mailbox` — race-free command handoff

- A `Mailbox` with `submit(command)` (any thread) and `drain() -> command | None`
  (tracking thread). The lock makes submit/drain atomic, so no command is lost
  in the read-clear window.
- **Semantics: last-wins.** `drain()` returns the most recent submitted command
  and clears. This preserves the current single-command-per-frame behavior (the
  operator's latest intent wins) while fixing the race. Queue semantics (apply
  every command in order) is a deliberate alternative if order is judged to
  matter; last-wins is recommended to avoid changing behavior beyond the fix.

### 3. `offthread` — keep blocking work off the caller

- A small `TaskRunner` (single worker) with `submit(fn, on_error=None)`. It runs
  blocking callables off the calling thread and routes exceptions to `on_error`
  (default: loud stderr report).
- A single worker also **serializes** side-effecting tasks, so two calibration
  runs cannot interleave. Note: the tracking loop runs on the main thread, not
  the runner, so this does **not** serialize calibration against the tracking
  loop — that race is fixed separately by a dedicated calibration snapshot
  filename (see call-site migrations). *(An earlier draft claimed the runner
  fixed both races; the reviewer caught the contradiction.)*
- Call sites: the HA button press (bridge) and the calibration handlers. Both
  currently run on the paho thread.

### 4. `retry` — bounded retry with backoff

- `retry_call(fn, *, attempts, base_delay, backoff=2.0, max_delay, retry_on,
  on_retry=None)`: bounded attempts with exponential backoff, pure Python.
- Used for transient external calls: the HA API press and the calibration
  snapshot fetch. **Not** for the tracking loop's snapshot — that path has a
  deliberate single-shot + `SNAPSHOT_FAILURE_LIMIT` give-up policy, and retrying
  inside it would change that accounting.
- **Decision:** `retry_on` matches transient failures — network/timeout errors
  and HTTP 5xx — and never 4xx (a bad token or config will not fix itself). The
  HA button press must be restructured to *raise* on transient failures (it
  currently catches everything and prints) so it is retryable at all; the
  off-thread runner's `on_error` then reports it loudly. Deliberate behavior
  change: a failed press no longer passes silently.

## Call-site migrations

- **`bridge.py`**
  - Replace the `_pending_command` slot with the `Mailbox`.
  - Route the HA button press and the calibration handlers through the
    `TaskRunner` (off the MQTT thread).
  - **Camera health:** on a snapshot failure, build
    `Observation(valid=False, camera_ok=False, position_pct=None,
    now=time.monotonic())` and feed it to `state_machine.update` so the health
    window and miss ladder see the failure. The frame still skips the publish
    path (there is no `res`, so no confidence/inference/y_pos to publish), and
    the existing `_estimator.reset()`, `_note_snapshot_failure()`, and
    `sleep(IDLE_INTERVAL)` all remain. **Both mechanisms run independently:**
    the `SNAPSHOT_FAILURE_LIMIT` counter still governs the cover-availability
    topic, and the state machine's miss ladder now also fires on these misses
    (previously it never saw them, because the failure path `continue`d before
    reaching the state machine). A pending command is **not** consumed on a
    failure frame (pass `command=None`, leave `_pending_command` set), so
    commands issued during a camera outage still apply on the first recovered
    frame — preserving current behavior. This is the highest-churn change: it
    alters which pinned tests break, and each piece is pinned with a new test.
  - Wrap the calibration snapshot fetch in `retry_call`.
- **`detector.py`**
  - `save_calibration` → atomic write; `load_calibration` → fail-loud /
    last-known-good read.
- **`calibration.py`**
  - `calibrate_open`: publish a failure result when the marker is not visible
    (matching `calibrate_closed`) instead of fabricating `y_open`. Use the actual
    frame height for the corridor ratio, not the hardcoded `1296.0`.
  - `calibrate_closed`: add sanity checks (y_closed within frame,
    `marker_width_px > 0`).
  - Use a dedicated snapshot filename (e.g. `ha_calibrate.jpg`) so calibration
    does not race the tracking loop on `ha_live.jpg`.
- **`web_dashboard.py`** — migrate onto the shared helpers (user's call)
  - Import and reuse `calibration.py`'s handlers instead of reimplementing
    capture inline, so the no-fabrication and dedicated-filename fixes apply.
  - `capture_open_endpoint`: no fabricated `y_open`; use the actual frame
    height for the corridor ratio (drop the hardcoded `1296.0`).
  - Route `/api/trigger`'s HA button press through the `TaskRunner` (off the
    server thread) with `retry_call`.
  - Capture endpoints and `/api/scan` use a dedicated snapshot filename so they
    do not race the tracking loop on `ha_live.jpg`.
- **`backend/scripts/calibrate.py`** — include, for consistency (my call)
  - Same no-fabrication fix as `calibration.py`: `y_open = max(180,
    y_closed - 550)` (line 181) and the hardcoded `1296.0` (line 185). It is a
    manual CLI tool rather than the production service, but the "never invent"
    anti-goal is stated generally, so leaving a known fabrication in a sibling
    file would be an inconsistency.
- **`snapshot.py`**
  - Gate the file write on the image check: a non-image response (failed
    magic-byte/content-type check) raises rather than being written to disk and
    passed to the detector.

## Test strategy

- **Step 0:** rebuild the venv (python3.15 + `requirements.txt`) so the full
  suite runs; confirm the previously stub-dependent errors clear.
- Unit tests for each resilience helper (pure Python, no cv2/broker needed).
- Pinned tests with mutation checks for each behavior change: camera-health
  wiring, `calibrate_open` no-fabrication, atomic persistence (no partial
  reads), mailbox race-freedom, off-thread runner, retry backoff.
- Update any existing pinned expectations that a behavior change invalidates,
  explicitly and with a comment (per the last round's precedent).

## What's left to the builder

- Exact module layout and names within `backend/resilience/`.
- Exact method signatures (the contracts above are fixed; naming is not).
- Retry parameter defaults (attempts/delays) — suggest 3 attempts, 0.5s base,
  4s cap; justify in code.
- Any additional races discovered during migration.

Resolved during review: opencv/numpy/paho/fastapi/uvicorn all have Python 3.15
arm64 wheels, so the venv rebuild (Step 0) is feasible and is not a blocker.