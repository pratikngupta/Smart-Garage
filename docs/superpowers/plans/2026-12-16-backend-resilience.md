# Backend Resilience Hardening — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a small shared resilience layer (`backend/resilience/`) and migrate every backend call site onto it, so transient failures degrade gracefully instead of losing commands, fabricating state, or blocking the broker.

**Architecture:** Four pure-Python helpers (atomic persistence, a race-free command mailbox, a single-worker off-thread runner, bounded retry) live in a new `backend/resilience/` package. The MQTT bridge, detector calibration, calibration handlers, snapshot client, web dashboard, and the CLI calibration script are migrated onto them. The door state machine and position estimator are untouched.

**Tech Stack:** Python 3.15, `unittest` + `unittest.mock` (no pytest), paho-mqtt, OpenCV, FastAPI/uvicorn. The resilience helpers import only `json`, `os`, `threading`, `time`, `sys`.

**Spec:** `docs/superpowers/specs/2026-12-16-backend-resilience-design.md`

## Global Constraints

- **Pure-Python core:** `backend/vision/door_state.py` and `backend/vision/position.py` must not import cv2/numpy/MQTT. The `backend/resilience/` helpers import only stdlib (`json`, `os`, `threading`, `time`, `sys`, `concurrent.futures`).
- **Test framework:** `unittest` + `unittest.mock`. No pytest. Run from the repo root: single test `.venv/bin/python -m unittest tests.<module> -v`, full suite `.venv/bin/python -m unittest discover -s tests -v`.
- **Test discipline:** behavior changes update pinned expectations explicitly, with a comment explaining why (see the precedent in `tests/test_bridge_controls.py` `DeadCameraAvailabilityTests`). Every behavior change gets a mutation check (revert the fix, confirm the test fails, restore).
- **Conventions:** loud `stderr` reporting via `print(..., file=sys.stderr)`, careful "why" comments, minimal diffs. Match existing style.
- **No new heavy dependencies.** Resilience helpers are stdlib-only.
- **Do not change** the MQTT topic vocabulary, HA discovery payloads, or the `SNAPSHOT_FAILURE_LIMIT` cover-availability policy.
- **Calibration isolation in tests:** set the `CALIBRATION_FILE` env var to a temp path (see `tests/test_bridge_controls.py:227`).

## Review Focus

The spec implies these failure modes; each is pinned by a test in the owning task below.

1. **A command issued during a camera outage must not be lost** — it applies on the first recovered frame. → Task 12 test `test_command_during_camera_outage_applies_on_recovery`.
2. **Two calibrations triggered back-to-back must serialize**, not interleave on the snapshot file. → Task 4 test `test_single_worker_serializes` pins the single-worker mechanism; Task 11 routes both calibration handlers through that runner.
3. **A corrupt calibration.json at process start** (no in-memory last-known-good) must fall back to defaults with a loud error, not crash or silently use a wrong ruler. → Task 6 test `test_corrupt_calibration_at_startup_falls_back_loudly`.
4. **An HA button press getting HTTP 401 must not retry** (a bad token will not fix itself) and must report loudly; a 503 must retry. → Task 5 (`retry_on` predicate) and Task 11 tests `test_ha_button_press_raises_on_transient_and_retries`, `test_ha_button_press_does_not_retry_a_4xx`.
5. **A snapshot endpoint returning HTTP 200 with an HTML error body must raise**, not write the garbage frame to disk and hand it to the detector. → Task 7 test `test_non_image_body_raises_and_writes_nothing`.

## File Structure

**Create:**
- `backend/resilience/__init__.py` — package marker (empty or re-exports).
- `backend/resilience/persistence.py` — `write_json_atomic`, `read_json_strict`.
- `backend/resilience/mailbox.py` — `Mailbox`.
- `backend/resilience/offthread.py` — `TaskRunner`.
- `backend/resilience/retry.py` — `retry_call`.
- `tests/test_resilience_persistence.py`, `tests/test_resilience_mailbox.py`, `tests/test_resilience_offthread.py`, `tests/test_resilience_retry.py`, `tests/test_snapshot.py`, `tests/test_calibration.py`, `tests/test_scripts_calibrate.py`, `tests/test_web_dashboard.py`.

**Modify:**
- `backend/vision/detector.py` — `load_calibration`/`save_calibration` delegate to persistence; last-known-good read.
- `backend/vision/snapshot.py` — gate the file write on the image check.
- `backend/mqtt/calibration.py` — no fabrication, dedicated snapshot filename, sanity checks.
- `backend/mqtt/bridge.py` — mailbox, TaskRunner routing, retry, camera-health wiring.
- `backend/web/web_dashboard.py` — migrate onto the shared helpers.
- `backend/scripts/calibrate.py` — no fabrication, actual frame height.

**Modify (tests):** `tests/test_bridge_controls.py`, `tests/test_detector.py`.

---
### Task 1: Environment — rebuild the venv to a green baseline

The checked-in `.venv` points at a deleted Python 3.14 (`.venv/bin/python` is a
broken symlink) and the system Python has no deps, so all 5 test modules fail to
import. Nothing downstream is verifiable until this is fixed. The reviewer
confirmed opencv/numpy/paho/fastapi/uvicorn all have Python 3.15 arm64 wheels.

**Files:**
- Modify: `.venv/` (recreate; not tracked by git)

**Interfaces:**
- Consumes: nothing.
- Produces: a working `.venv/bin/python` and a green test baseline every later task runs against.

- [ ] **Step 1: Recreate the venv and install dependencies**

```bash
rm -rf .venv
python3.15 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements.txt
```

Expected: installs complete with no resolution errors. If an opencv/numpy wheel
is missing for 3.15, STOP and report — do not substitute a different Python.

- [ ] **Step 2: Confirm the full suite runs green**

Run: `.venv/bin/python -m unittest discover -s tests -v`
Expected: ~113 tests run, **0 errors, 0 failures**. The 5 import errors
(`paho`, `requests`, `cv2`) are gone. If any test fails, investigate before
proceeding — later tasks assume this baseline is green.

- [ ] **Step 3: Commit**

No code changed (the venv is gitignored). Skip the commit; this task's deliverable
is the verified environment.

---

### Task 2: Resilience — atomic, fail-loud JSON persistence

**Files:**
- Create: `backend/resilience/__init__.py`
- Create: `backend/resilience/persistence.py`
- Test: `tests/test_resilience_persistence.py`

**Interfaces:**
- Consumes: nothing (stdlib only).
- Produces:
  - `write_json_atomic(path: str | Path, data: dict) -> None` — writes to a temp
    file in the same directory, then `os.replace()`; never leaves a partial file.
  - `read_json_strict(path: str | Path) -> dict` — returns the parsed mapping;
    raises `FileNotFoundError` if the file is missing, and lets
    `json.JSONDecodeError`/`OSError` propagate if it is present but unreadable or
    corrupt. The caller (detector) decides the fallback.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_resilience_persistence.py
import json, tempfile, unittest
from pathlib import Path
from backend.resilience.persistence import write_json_atomic, read_json_strict

class PersistenceTests(unittest.TestCase):
    def test_write_then_read_roundtrips(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"
            write_json_atomic(p, {"y_closed": 796})
            assert read_json_strict(p) == {"y_closed": 796}

    def test_missing_file_raises_filenotfound(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(FileNotFoundError):
                read_json_strict(Path(d) / "nope.json")

    def test_corrupt_file_raises_jsondecodeerror(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"; p.write_text("{not json")
            with self.assertRaises(json.JSONDecodeError):
                read_json_strict(p)

    def test_atomic_write_leaves_no_temp_file_and_no_partial(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"
            write_json_atomic(p, {"a": 1})
            # Only cal.json exists afterwards; no stray temp file.
            assert [f.name for f in Path(d).iterdir()] == ["cal.json"]
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_resilience_persistence -v`
Expected: FAIL / error — `backend.resilience.persistence` does not exist yet.

- [ ] **Step 3: Implement `persistence.py`**

`write_json_atomic`: `tempfile.NamedTemporaryFile(dir=parent, delete=False,
suffix=".tmp")`, `json.dump`, flush + `os.fsync`, close, then `os.replace(tmp,
path)`. On any exception before replace, unlink the temp file. `read_json_strict`:
`with open(path) as f: return json.load(f)` — let `FileNotFoundError` and
`JSONDecodeError` propagate unchanged. Add a module docstring explaining the
atomic-replace contract and why readers must never see a partial file.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_resilience_persistence -v`
Expected: PASS (4 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/resilience/__init__.py backend/resilience/persistence.py tests/test_resilience_persistence.py
git commit -m "feat(resilience): atomic, fail-loud JSON persistence"
```

---

### Task 3: Resilience — race-free command mailbox

**Files:**
- Create: `backend/resilience/mailbox.py`
- Test: `tests/test_resilience_mailbox.py`

**Interfaces:**
- Consumes: nothing (stdlib only).
- Produces: `Mailbox` with `submit(item) -> None` (any thread; last write wins)
  and `drain() -> item | None` (one thread; returns the most recent item and
  clears, or `None` if empty). Lock-protected so submit/drain are atomic.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_resilience_mailbox.py
import threading, unittest
from backend.resilience.mailbox import Mailbox

class MailboxTests(unittest.TestCase):
    def test_drain_returns_last_submitted_and_clears(self):
        m = Mailbox(); m.submit("open"); m.submit("stop")
        assert m.drain() == "stop"      # last-wins
        assert m.drain() is None        # cleared

    def test_concurrent_submit_never_loses_the_last_write(self):
        m = Mailbox(); n = 200
        def hammer(i):
            for _ in range(50): m.submit(i)
        ts = [threading.Thread(target=hammer, args=(i,)) for i in range(n)]
        [t.start() for t in ts]; [t.join() for t in ts]
        # A drain returns *some* submitted value, and the mailbox empties.
        assert m.drain() is not None
        assert m.drain() is None
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_resilience_mailbox -v`
Expected: FAIL / error — `backend.resilience.mailbox` does not exist.

- [ ] **Step 3: Implement `mailbox.py`**

`Mailbox.__init__` sets `self._lock = threading.Lock()` and `self._item = None`.
`submit` assigns under the lock. `drain` reads-and-clears under the lock and
returns the item. Docstring: state the last-wins semantics and that the lock is
what closes the read-clear window the bridge's old `_pending_command` slot left
open.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_resilience_mailbox -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/resilience/mailbox.py tests/test_resilience_mailbox.py
git commit -m "feat(resilience): race-free last-wins command mailbox"
```

---

### Task 4: Resilience — single-worker off-thread runner

**Files:**
- Create: `backend/resilience/offthread.py`
- Test: `tests/test_resilience_offthread.py`

**Interfaces:**
- Consumes: nothing (stdlib only).
- Produces: `TaskRunner` with `submit(fn, on_error=None) -> concurrent.futures.Future`
  (runs `fn` on one worker thread, so side-effecting tasks serialize; exceptions
  go to `on_error(exc)` or a loud stderr report) and `shutdown(wait=True) -> None`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_resilience_offthread.py
import threading, unittest
from backend.resilience.offthread import TaskRunner

class TaskRunnerTests(unittest.TestCase):
    def test_runs_fn_off_the_calling_thread(self):
        r = TaskRunner(); done = threading.Event(); where = []
        def work(): where.append(threading.current_thread().name); done.set()
        r.submit(work); assert done.wait(2)
        assert where and where[0] != threading.current_thread().name
        r.shutdown()

    def test_exceptions_go_to_on_error_not_the_caller(self):
        r = TaskRunner(); boom = RuntimeError("x"); seen = []; got = threading.Event()
        def bad(): raise boom
        r.submit(bad, on_error=lambda e: (seen.append(e), got.set()))
        assert got.wait(2); assert seen == [boom]
        r.shutdown()

    def test_single_worker_serializes(self):
        r = TaskRunner(); order = []; lock = threading.Lock()
        def mk(i):
            def w():
                with lock: order.append(("start", i))
                import time; time.sleep(0.02)
                with lock: order.append(("end", i))
            return w
        futs = [r.submit(mk(i)) for i in range(3)]
        [f.result(5) for f in futs]
        # No two "start" entries interleave: each task completes before the next.
        starts = [i for k, i in order if k == "start"]
        assert starts == sorted(starts) and len(set(starts)) == len(starts)
        r.shutdown()
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_resilience_offthread -v`
Expected: FAIL / error — `backend.resilience.offthread` does not exist.

- [ ] **Step 3: Implement `offthread.py`**

Back it with `concurrent.futures.ThreadPoolExecutor(max_workers=1,
thread_name_prefix="resilience-worker")`. `submit` wraps `fn` in a closure that
calls `fn()` and, on `Exception`, invokes `on_error(e)` if given else
`print(f"[offthread] task failed: {e}", file=sys.stderr)`; return the executor's
Future. `shutdown` delegates to the executor. Docstring: one worker serializes
side-effecting tasks (concurrent calibrations); it does NOT serialize against the
tracking loop, which runs on the main thread.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_resilience_offthread -v`
Expected: PASS (3 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/resilience/offthread.py tests/test_resilience_offthread.py
git commit -m "feat(resilience): single-worker off-thread task runner"
```

---

### Task 5: Resilience — bounded retry with backoff

**Files:**
- Create: `backend/resilience/retry.py`
- Test: `tests/test_resilience_retry.py`

**Interfaces:**
- Consumes: nothing (stdlib only).
- Produces:
  `retry_call(fn, *, attempts=3, base_delay=0.5, backoff=2.0, max_delay=4.0,
  retry_on=None, on_retry=None)` where `retry_on` is an optional
  `(Exception) -> bool` predicate (default: retry on every exception) and
  `on_retry(attempt, exc)` is an optional observer. Sleeps
  `min(max_delay, base_delay * backoff**(attempt-1))` between attempts; re-raises
  the last exception when attempts are exhausted or `retry_on` refuses.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_resilience_retry.py
import unittest
from unittest import mock
from backend.resilience.retry import retry_call

class RetryTests(unittest.TestCase):
    def test_succeeds_after_transient_failures(self):
        calls = []
        def fn():
            calls.append(1)
            if len(calls) < 3: raise TimeoutError("blip")
            return "ok"
        with mock.patch("time.sleep"):
            assert retry_call(fn, attempts=3, base_delay=0.5) == "ok"
        assert len(calls) == 3

    def test_gives_up_after_attempts_and_reraises(self):
        def fn(): raise ValueError("always")
        with mock.patch("time.sleep"), self.assertRaises(ValueError):
            retry_call(fn, attempts=2, base_delay=0.5)

    def test_retry_on_predicate_stops_early(self):
        calls = []
        def fn():
            calls.append(1); raise PermissionError("401")
        pred = lambda e: not isinstance(e, PermissionError)  # do not retry 4xx-like
        with mock.patch("time.sleep"), self.assertRaises(PermissionError):
            retry_call(fn, attempts=5, retry_on=pred)
        assert len(calls) == 1  # refused on the first failure

    def test_backoff_delays_are_bounded(self):
        sleeps = []
        def fn(): raise TimeoutError()
        with mock.patch("time.sleep", side_effect=sleeps.append):
            with self.assertRaises(TimeoutError):
                retry_call(fn, attempts=4, base_delay=0.5, backoff=2.0, max_delay=4.0)
        assert sleeps == [0.5, 1.0, 2.0]  # 0.5, 1.0, 2.0 (next would be 4.0 but we stop)
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_resilience_retry -v`
Expected: FAIL / error — `backend.resilience.retry` does not exist.

- [ ] **Step 3: Implement `retry.py`**

Loop `attempt` in `1..attempts`: `try: return fn()` except `Exception as e`: if
`attempt == attempts` or (`retry_on` and not `retry_on(e)`) raise; else compute
the bounded delay, call `on_retry(attempt, e)` if given, `time.sleep(delay)`.
Docstring: why this exists (transient external calls) and why it is deliberately
NOT used for the tracking loop's snapshot (that path has the
`SNAPSHOT_FAILURE_LIMIT` give-up policy).

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_resilience_retry -v`
Expected: PASS (4 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/resilience/retry.py tests/test_resilience_retry.py
git commit -m "feat(resilience): bounded retry with backoff"
```

---

### Task 6: Detector — calibration delegates to persistence, fails loud

**Files:**
- Modify: `backend/vision/detector.py` (`load_calibration`, `save_calibration`)
- Test: `tests/test_detector.py` (add a `CalibrationPersistenceTests` class)

**Interfaces:**
- Consumes: `backend.resilience.persistence.write_json_atomic`,
  `read_json_strict` (Task 2).
- Produces: `load_calibration(path=None) -> dict` and
  `save_calibration(new_data, path=None) -> dict` keep their exact current
  signatures and the `CALIBRATION_FILE` env override, so every caller is
  unaffected. New behavior only.

Behavior contract for `load_calibration`:
- File missing → `dict(DEFAULT_CALIBRATION)` (unchanged).
- File present, mtime unchanged, cache warm → cached merge (unchanged).
- File present and valid → merged cache, mtime recorded (unchanged).
- File present but corrupt/unreadable → return the last successfully-parsed
  cache if one exists, else defaults, and report to stderr **at most once per
  distinct file mtime** (a persistently corrupt file must not spam stderr every
  frame, since `_refresh_calibration` calls this per frame). Track the last
  warned mtime in a module global.
- `save_calibration` writes through `write_json_atomic` (no truncate-then-write).

- [ ] **Step 1: Write the failing tests**

Add `CalibrationPersistenceTests(unittest.TestCase)` to `tests/test_detector.py`.
Each test sets `CALIBRATION_FILE` to a temp path (pattern at
`tests/test_bridge_controls.py:227`) and reloads the detector module state. Key
assertions:
- `test_missing_calibration_returns_defaults` — no file → `y_closed` equals the
  `DEFAULT_CALIBRATION` value.
- `test_corrupt_calibration_keeps_last_known_good` — save a good calibration,
  load it, overwrite the file with `"{bad"`, load again → returns the good
  `y_closed`, **not** the default.
- `test_corrupt_calibration_at_startup_falls_back_loudly` — corrupt file, cold
  cache → returns defaults **and** prints a loud stderr warning. (Review Focus
  #3.) Capture stderr with `mock.patch("sys.stderr", new_callable=...)` or
  `contextlib.redirect_stderr`.
- `test_corrupt_calibration_warns_once_per_mtime` — corrupt file, two loads →
  exactly one warning line.
- `test_save_calibration_writes_atomically` — after `save_calibration`, the file
  parses and no `*.tmp` remains in the directory.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_detector.CalibrationPersistenceTests -v`
Expected: the corrupt-keeps-last-known-good and warn-once tests FAIL (current
code silently returns defaults); the atomic-write test may pass already.

- [ ] **Step 3: Implement**

Rewire `load_calibration` to call `read_json_strict` inside a try/except that
implements the contract above (keep the existing mtime cache; add a
`_CALIBRATION_WARNED_MTIME` global). Rewire `save_calibration` to build the
merged dict then `write_json_atomic(calib_file, current)`, then update the cache
and mtime. Keep the `DEFAULT_CALIBRATION` merge and the `CALIBRATION_FILE`
override. Add a comment explaining the once-per-mtime warning.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_detector -v`
Expected: PASS, and the pre-existing `test_mqtt_calibrate_closed_records_marker_width`
still passes (it patches `save_calibration`, so it is unaffected).

- [ ] **Step 5: Commit**

```bash
git add backend/vision/detector.py tests/test_detector.py
git commit -m "fix(detector): atomic calibration writes, loud last-known-good reads"
```

---

### Task 7: Snapshot — refuse to write non-image bodies

**Files:**
- Modify: `backend/vision/snapshot.py` (`take_snapshot`)
- Test: `tests/test_snapshot.py` (create)

**Interfaces:**
- Consumes: nothing new.
- Produces: `take_snapshot(...)` keeps its signature but now raises
  `RuntimeError` (with the response detail) when the body is not an image,
  instead of writing it to disk. Callers that already catch exceptions (the
  bridge run loop, the calibration handlers) treat it as a failed frame.

Acceptance rule: a response is an image when its `Content-Type` contains
`"image"`, or its first bytes are JPEG (`\xff\xd8`) or PNG (`\x89PNG`).
Otherwise raise and write nothing.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_snapshot.py
import tempfile, unittest
from pathlib import Path
from unittest import mock
import requests
from backend.vision import snapshot

def _resp(content, content_type):
    r = mock.Mock(); r.content = content
    r.headers = {"Content-Type": content_type}; r.raise_for_status = mock.Mock()
    return r

class SnapshotImageGateTests(unittest.TestCase):
    def test_non_image_body_raises_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            sess = mock.Mock(); sess.get.return_value = _resp(b"<html>err</html>", "text/html")
            with self.assertRaises(RuntimeError):
                snapshot.take_snapshot(base_url="http://x/ep", output_dir=d,
                                       custom_filename="f.jpg", session=sess)
            assert list(Path(d).glob("*.jpg")) == []   # Review Focus #5

    def test_valid_jpeg_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            sess = mock.Mock(); sess.get.return_value = _resp(b"\xff\xd8\xff jpg", "application/octet-stream")
            p = snapshot.take_snapshot(base_url="http://x/ep", output_dir=d,
                                       custom_filename="f.jpg", session=sess)
            assert Path(p).exists()
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_snapshot -v`
Expected: `test_non_image_body_raises_and_writes_nothing` FAILS (current code
warns but writes the file and returns a path).

- [ ] **Step 3: Implement**

Replace the warn-only block in `take_snapshot` with the acceptance rule: if the
content type is not an image and the magic bytes are neither JPEG nor PNG,
`raise RuntimeError(f"Snapshot endpoint returned a non-image body "
f"(content-type '{content_type}')")` **before** opening the output file. Keep
the success path and logging unchanged for real images.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_snapshot -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/vision/snapshot.py tests/test_snapshot.py
git commit -m "fix(snapshot): refuse to persist non-image response bodies"
```

---

### Task 8: Calibration handlers — no fabrication, dedicated file, sanity checks

**Files:**
- Modify: `backend/mqtt/calibration.py` (`calibrate_closed`, `calibrate_open`)
- Test: `tests/test_calibration.py` (create)

**Interfaces:**
- Consumes: `take_snapshot` (Task 7), `find_aruco_marker`, `load_calibration`,
  `save_calibration` (Task 6).
- Produces: `calibrate_closed(client, webhook_url, wake_event)` and
  `calibrate_open(client, webhook_url, wake_event)` keep their signatures. New
  behavior: no fabricated `y_open`; a dedicated snapshot filename; sanity
  checks on the closed baseline.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_calibration.py` with a `_RecordingClient` (records
`published`) and a `_FakeFrame`, mirroring `tests/test_detector.py`. Patch
`calibration.take_snapshot`, `calibration.cv2`, `calibration.find_aruco_marker`,
`calibration.save_calibration` as the existing calibrate tests do. Assertions:
- `test_calibrate_open_without_marker_publishes_failure` — marker `None` →
  published result `success is False`, and `save_calibration` was **not**
  called (no fabricated `y_open` written).
- `test_calibrate_open_uses_actual_frame_height` — marker found in a frame of
  height `H` → the saved `corridor_y_min_ratio` is computed from `H`, not
  `1296.0`. (Assert the exact ratio for a chosen `y_open`/`H`.)
- `test_calibrate_closed_rejects_nonpositive_marker_width` — marker width `0`
  → `success is False`, `save_calibration` not called.
- `test_handlers_use_dedicated_snapshot_filename` — `take_snapshot` called with
  `custom_filename="ha_calibrate.jpg"` in both handlers.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_calibration -v`
Expected: the no-fabrication and frame-height tests FAIL (current code
fabricates `y_open` and hardcodes `1296.0`).

- [ ] **Step 3: Implement**

- Both handlers: `custom_filename="ha_calibrate.jpg"`.
- `calibrate_open`: if `img is None` or `find_aruco_marker(img)` is `None`,
  publish `{"success": False, "error": ..., "action": "calibrate_open"}` and
  return **without** calling `save_calibration`. Only when a marker is found set
  `y_open = marker["center_y"]` and compute
  `corridor_y_min_ratio = max(0.05, round(y_open / float(h_img) - 0.05, 3))`
  using the real frame height `h_img` (drop `1296.0`).
- `calibrate_closed`: after locating the marker, sanity-check
  `0 <= cy < h_img` and `marker["width"] > 0`; on failure publish a `success:
  False` result and return without saving. Keep the existing marker-width
  recording.
- Keep each handler's `try/except` publishing a failure result.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_calibration tests.test_detector -v`
Expected: PASS. The pre-existing
`test_mqtt_calibrate_closed_records_marker_width` (in `test_detector.py`) must
still pass — its marker has a positive width and is in-frame, so the new sanity
checks accept it.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/calibration.py tests/test_calibration.py
git commit -m "fix(calibration): fail cleanly instead of fabricating, dedicated snapshot file"
```

---

### Task 9: CLI calibration — no fabrication, actual frame height

**Files:**
- Modify: `backend/scripts/calibrate.py` (`calibrate_open`)
- Test: `tests/test_scripts_calibrate.py` (create)

**Interfaces:**
- Consumes: `load_calibration`, `save_calibration` (Task 6).
- Produces: `calibrate_open(image_path=None, webhook_url=..., y_open_manual=None)`
  keeps its signature. When neither a visible marker nor `y_open_manual` is
  available it raises instead of writing a fabricated limit.

- [ ] **Step 1: Write the failing tests**

Create `tests/test_scripts_calibrate.py`. Patch
`scripts.calibrate.capture_frame` and `scripts.calibrate.locate_marker` (and
`save_calibration` to record). Assertions:
- `test_calibrate_open_without_marker_raises_and_saves_nothing` — `locate_marker`
  returns `None`, `y_open_manual=None` → raises, `save_calibration` not called.
- `test_calibrate_open_uses_actual_frame_height` — marker found, frame height
  `H` → saved `corridor_y_min_ratio` derived from `H`, not `1296.0`.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_scripts_calibrate -v`
Expected: both FAIL (current code fabricates `y_open = max(180, y_closed-550)`
and hardcodes `1296.0`).

- [ ] **Step 3: Implement**

In `calibrate_open`: when `y_open_manual is None` and no marker is found, raise
`RuntimeError("Tag not visible in OPEN frame; pass y_open_manual or make the
tag visible")` instead of fabricating. Compute `y_min` from the captured frame's
real height (`img.shape[0]`) rather than `1296.0`. Keep the `y_open_manual` and
marker-found paths.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_scripts_calibrate -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add backend/scripts/calibrate.py tests/test_scripts_calibrate.py
git commit -m "fix(cli-calibrate): no fabricated y_open, use real frame height"
```

---

### Task 10: Bridge — race-free command handoff via Mailbox

**Files:**
- Modify: `backend/mqtt/bridge.py` (`__init__`, `_on_message`, `_track_frame`)
- Test: `tests/test_bridge_controls.py`

**Interfaces:**
- Consumes: `backend.resilience.mailbox.Mailbox` (Task 3),
  `backend.vision.door_state.Command` (existing).
- Produces: `HomeAssistantMQTTBridge` exposes `self._command_mailbox` (a
  `Mailbox`) instead of the `_pending_command` attribute. `_track_frame` drains
  it. No test currently references `_pending_command`, so the swap is
  behavior-preserving apart from closing the race.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_bridge_controls.py` (follow the `FakeMessage` +
`bridge._on_message(...)` pattern at line 115):
- `test_on_message_open_submits_a_command_to_the_mailbox` — send
  `FakeMessage(TRIGGER_TOPIC, "OPEN")` (a topic reaching the payload branch),
  then assert `bridge._command_mailbox.drain()` returns a `Command` with
  `kind == "open"` and `direction == "opening"`, and a second `drain()` is
  `None`.
- `test_last_command_wins_across_the_read_clear_window` — submit two commands
  (e.g. `OPEN` then `STOP`) before draining; `drain()` returns the `STOP`
  command (last-wins), matching the old slot's intent.
- `test_track_frame_consumes_exactly_one_command` — submit one command, call
  `bridge._track_frame(_detection(valid=True, open_percent=42))`, assert the
  mailbox is now empty.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls -v`
Expected: the new tests FAIL — `bridge` has no `_command_mailbox`.

- [ ] **Step 3: Implement**

- `__init__`: replace `self._pending_command: Command | None = None` with
  `self._command_mailbox = Mailbox()`; import `Mailbox` from
  `backend.resilience.mailbox`.
- `_on_message`: replace each `self._pending_command = Command(...)` (the
  OPEN/CLOSE/STOP branch and the `"trigger" in topic` branch) with
  `self._command_mailbox.submit(Command(...))`.
- `_track_frame`: replace
  `command = self._pending_command; self._pending_command = None` with
  `command = self._command_mailbox.drain()`.
- Add a comment noting the Mailbox closes the read-clear race.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls -v`
Expected: PASS, and all pre-existing bridge tests still pass.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/bridge.py tests/test_bridge_controls.py
git commit -m "fix(bridge): race-free command mailbox replaces the pending-command slot"
```

---

### Task 11: Bridge — blocking external calls off-thread, with retry

**Files:**
- Modify: `backend/mqtt/bridge.py` (`__init__`, `_on_message`,
  `trigger_garage_button`)
- Modify: `backend/mqtt/calibration.py` (wrap the snapshot fetch in retry)
- Test: `tests/test_bridge_controls.py`, `tests/test_calibration.py`

**Interfaces:**
- Consumes: `backend.resilience.offthread.TaskRunner` (Task 4),
  `backend.resilience.retry.retry_call` (Task 5), the calibration handlers
  (Task 8).
- Produces: `HomeAssistantMQTTBridge` exposes `self._task_runner` (a
  `TaskRunner`). `trigger_garage_button()` raises on transient failures (so
  `retry_call` can act) and reports non-transient ones loudly. The MQTT callback
  thread no longer runs the HA press or the calibration handlers inline.

- [ ] **Step 1: Write the failing tests**

In `tests/test_bridge_controls.py`:
- `test_calibration_handlers_run_off_the_callback_thread` — patch
  `bridge_module.cal.calibrate_closed` with a function that records
  `threading.current_thread().name` and sets an Event; send
  `FakeMessage(CALIBRATE_CLOSED_TOPIC, "x")`; assert the recorded thread is not
  the caller's and the Event fires within a timeout. (Mock `TaskRunner.submit`
  is NOT used — the real runner runs it on its worker.)
- `test_ha_button_press_raises_on_transient_and_retries` — patch
  `bridge_module.requests.post` to raise `requests.exceptions.Timeout` once then
  return a 200 response; patch `time.sleep`; call
  `bridge.trigger_garage_button()`; assert it succeeds and `requests.post` was
  called twice.
- `test_ha_button_press_does_not_retry_a_4xx` — patch `requests.post` to return
  a 401 response; assert `trigger_garage_button()` reports the failure (loud
  stderr) and does NOT retry (one call), and does not raise. (Review Focus #4.)

In `tests/test_calibration.py`:
- `test_calibrate_snapshot_retries_a_transient_failure` — patch
  `calibration.take_snapshot` to raise `requests.exceptions.Timeout` once then
  return a path; patch `time.sleep`; assert `calibrate_closed` reaches
  `find_aruco_marker` (i.e. it retried) and publishes `success is True`.

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls tests.test_calibration -v`
Expected: the new tests FAIL (no `_task_runner`; `trigger_garage_button`
swallows everything; calibration does not retry).

- [ ] **Step 3: Implement**

- `bridge.py __init__`: `self._task_runner = TaskRunner()`; import it.
- `_on_message`: wrap the two `cal.calibrate_*` calls and the
  `self.trigger_garage_button()` calls in
  `self._task_runner.submit(lambda: ...)` so they leave the MQTT thread. Keep
  the `current_pct` guards on the callback thread (they read bridge state).
- `trigger_garage_button`: restructure so a transient failure
  (`requests.exceptions.Timeout`, `ConnectionError`, or HTTP >= 500) raises a
  `RuntimeError` (retryable) while a 4xx prints a loud stderr report and
  returns. Wrap the whole body in
  `retry_call(..., retry_on=lambda e: isinstance(e, RuntimeError))` with the
  Task-5 defaults. `on_error` (via the runner) reports final failure loudly.
- `calibration.py`: wrap each handler's `take_snapshot(...)` call in
  `retry_call(..., retry_on=lambda e: isinstance(e, (requests.exceptions.Timeout,
  requests.exceptions.ConnectionError)))`. Add `import requests` if absent.
- Give `TaskRunner` a `shutdown()` call in `bridge.stop()` (best-effort).

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls tests.test_calibration -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/bridge.py backend/mqtt/calibration.py tests/test_bridge_controls.py tests/test_calibration.py
git commit -m "fix(bridge): off-thread HA press and calibration, with bounded retry"
```

---

### Task 12: Bridge — camera health reaches the state machine

The highest-churn change. The snapshot-failure path currently `continue`s before
the state machine, so its miss ladder and health window never see a dead camera.
Feed it a miss observation. **Both mechanisms stay independent:** the
`SNAPSHOT_FAILURE_LIMIT` counter still governs `DOOR_AVAILABILITY_TOPIC`, and
the miss ladder now also fires.

**Files:**
- Modify: `backend/mqtt/bridge.py` (the `run()` snapshot-failure `except` block)
- Test: `tests/test_bridge_controls.py`

**Interfaces:**
- Consumes: `Observation` (existing), the state machine (existing), the mailbox
  (Task 10).
- Produces: on a snapshot failure the bridge calls
  `self._state_machine.update(Observation(valid=False, camera_ok=False,
  position_pct=None, now=time.monotonic()), None)` before sleeping. The
  mailbox is **not** drained on a failure frame, so a command issued during an
  outage applies on the first recovered frame.

- [ ] **Step 1: Write the failing tests**

Add to `tests/test_bridge_controls.py`, reusing
`DeadCameraAvailabilityTests._bridge_over_snapshot_outcomes`:
- `test_camera_failure_feeds_the_miss_ladder` — one `"fail"` outcome →
  `bridge._state_machine._miss_count == 1` and the health window's last entry
  is `False`.
- `test_camera_failure_does_not_touch_availability_counter` — one `"fail"` →
  `bridge._consecutive_snapshot_failures == 1` (unchanged behavior) AND the
  state machine saw a miss (both mechanisms ran).
- `test_command_during_camera_outage_applies_on_recovery` — submit an `OPEN`
  command to the mailbox, run `["fail", "ok"]`; assert the failure frame did
  **not** drain the mailbox (command still pending after the fail) and the
  recovered frame consumed it. (Review Focus #1.)

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls -v`
Expected: the miss-ladder and outage-command tests FAIL (the failure path never
reaches the state machine today).

- [ ] **Step 3: Implement**

In the `run()` snapshot-failure `except` block, after
`self._note_snapshot_failure(t_now)` add:
```python
self._state_machine.update(
    Observation(valid=False, camera_ok=False, position_pct=None,
                now=time.monotonic()),
    None,
)
```
Keep `_estimator.reset()`, `_note_snapshot_failure`, `sleep(IDLE_INTERVAL)`, and
`continue` exactly as they are. Do **not** drain the mailbox here. Add a comment
explaining that the availability counter and the miss ladder are independent and
both run, and that commands are held (not consumed) during the outage.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest tests.test_bridge_controls -v`
Expected: PASS. The four pre-existing `DeadCameraAvailabilityTests` must still
pass unchanged (availability is counter-driven, not miss-ladder-driven). If any
break, the change leaked into availability — investigate, do not edit the test.

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/bridge.py tests/test_bridge_controls.py
git commit -m "fix(bridge): camera failures feed the state-machine miss ladder"
```

---

### Task 13: Web dashboard — migrate onto the shared helpers

**Files:**
- Modify: `backend/mqtt/calibration.py` (extract pure computation helpers)
- Modify: `backend/web/web_dashboard.py` (capture endpoints, `/api/scan`,
  `/api/trigger`)
- Test: `tests/test_detector.py` (web capture tests live here), new
  `tests/test_web_dashboard.py`

**Interfaces:**
- Consumes: `TaskRunner` (Task 4), `retry_call` (Task 5), the calibration
  handlers (Task 8).
- Produces: in `backend/mqtt/calibration.py`, two pure module-level functions:
  - `compute_closed_updates(img) -> dict` — marker → CLOSED calibration updates;
    raises `ValueError` when no marker or a sanity check fails.
  - `compute_open_updates(img, calib) -> dict` — marker → OPEN updates using the
    real frame height; raises `ValueError` when no marker.
  `calibrate_closed`/`calibrate_open` become thin wrappers (capture → compute →
  publish). `web_dashboard.py` imports and calls these instead of reimplementing
  capture inline.

- [ ] **Step 1: Write the failing tests**

In `tests/test_web_dashboard.py` (create; use the `import_web_dashboard` +
fake-`cv2` pattern from `tests/test_detector.py`):
- `test_capture_open_no_marker_returns_failure_and_saves_nothing` — marker
  `None` → `success is False`, `save_calibration` not called.
- `test_capture_open_uses_actual_frame_height` — marker found, frame height `H`
  → saved `corridor_y_min_ratio` derived from `H`.
- `test_capture_and_scan_use_a_dedicated_snapshot_filename` — `take_snapshot`
  called with a filename other than `ha_live.jpg`.
- `test_trigger_endpoint_does_not_block_on_ha` — patch the HA POST to sleep;
  assert `/api/trigger` returns promptly (the press runs on the runner).

In `tests/test_detector.py`, keep `test_dashboard_capture_closed_records_marker_width`
passing (it now exercises the shared `compute_closed_updates`).

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/bin/python -m unittest tests.test_web_dashboard tests.test_detector -v`
Expected: the new web tests FAIL (endpoints still fabricate / use `ha_live.jpg`
/ block).

- [ ] **Step 3: Implement**

- `calibration.py`: move the marker→updates math out of `calibrate_closed`/
  `calibrate_open` into `compute_closed_updates(img)` /
  `compute_open_updates(img, calib)` (pure; raise `ValueError` on no marker or
  failed sanity check; use the real frame height). Rewrite the handlers to call
  them, keeping the MQTT publish / `wake_event` / `try-except` behavior.
- `web_dashboard.py`:
  - `capture_closed_endpoint` / `capture_open_endpoint`: call the shared
    compute helpers (catch `ValueError` → `success: False` JSONResponse); use a
    dedicated snapshot filename (e.g. `ha_web_calibrate.jpg`).
  - `/api/scan`: use a dedicated filename (e.g. `ha_web_scan.jpg`) so it does
    not race the tracking loop's `ha_live.jpg`.
  - `/api/trigger`: route the HA `requests.post` through a module-level
    `TaskRunner` + `retry_call` (transient-only, per Task 5's predicate) so the
    endpoint returns without blocking on HA.
- Keep the endpoints' existing `try/except` → `JSONResponse` shape.

- [ ] **Step 4: Run to verify they pass**

Run: `.venv/bin/python -m unittest discover -s tests -v`
Expected: full suite PASS (0 failures, 0 errors).

- [ ] **Step 5: Commit**

```bash
git add backend/mqtt/calibration.py backend/web/web_dashboard.py tests/test_web_dashboard.py tests/test_detector.py
git commit -m "refactor(web): calibration capture onto shared helpers, off-thread trigger"
```

---

## Done

All 13 tasks complete. The backend has a shared resilience layer
(`backend/resilience/`), every blocking external call runs off the MQTT/server
threads with bounded retry, calibration persistence is atomic and fails loud,
`camera_ok` reflects reality, and no code path fabricates a calibration or a
position. The full test suite is green.
