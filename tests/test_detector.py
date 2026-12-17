# tests/test_detector.py
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from backend.vision.detector import check_plausibility

# Calibration fixture mirroring calibration.json (reference resolution 2304x1296).
CALIB = {
    "reference_resolution": [2304, 1296],
    "y_closed": 453,
    "y_open": 180,
    "door_frame_left": 522,
    "door_frame_right": 1546,
    "y_plausibility_margin_ratio": 0.15,
    "marker_size_tolerance": 0.35,
}


def detection(datum_y=300, box=(900, 270, 120, 60)):
    return {"datum_y": datum_y, "box": box}


def frame_with_marker(top_y, left_x=900, size=200):
    """White 2304x1296 frame (the calibration reference resolution) with
    ArUco marker #0 pasted at (top_y, left_x)."""
    import cv2

    marker = cv2.aruco.generateImageMarker(
        cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50), 0, size
    )
    frame = np.full((1296, 2304, 3), 255, np.uint8)
    frame[top_y : top_y + size, left_x : left_x + size] = cv2.cvtColor(
        marker, cv2.COLOR_GRAY2BGR
    )
    return frame


class CheckPlausibilityTests(unittest.TestCase):
    def test_detection_within_travel_is_valid(self):
        # travel = 453-180 = 273; margin = 0.15*273 = 40.95 -> valid band [139.05, 493.95]
        ok, reason = check_plausibility(detection(datum_y=300), CALIB, 1.0, 1.0)
        assert ok is True
        assert reason is None

    def test_detection_below_closed_is_out_of_travel(self):
        # 500 is below y_closed=453 and beyond the 40.95px margin (493.95)
        ok, reason = check_plausibility(detection(datum_y=500), CALIB, 1.0, 1.0)
        assert ok is False
        assert reason == "out_of_travel"

    def test_detection_above_open_is_out_of_travel(self):
        # 100 is above y_open=180 and beyond the margin (139.05)
        ok, reason = check_plausibility(detection(datum_y=100), CALIB, 1.0, 1.0)
        assert ok is False
        assert reason == "out_of_travel"

    def test_detection_outside_door_frame_is_rejected(self):
        # Box centred at x=100 lies left of door_frame_left=522
        ok, reason = check_plausibility(detection(box=(50, 270, 100, 60)), CALIB, 1.0, 1.0)
        assert ok is False
        assert reason == "outside_door_frame"

    def test_implausible_marker_width_is_rejected(self):
        calib = dict(CALIB, marker_width_px=100)
        # Detected width 200 deviates 100% from the calibrated 100px, beyond ±35%
        ok, reason = check_plausibility(detection(box=(900, 270, 200, 60)), calib, 1.0, 1.0)
        assert ok is False
        assert reason == "implausible_size"

    def test_missing_marker_width_skips_size_check(self):
        # This hand-built fixture omits marker_width_px; real CLOSED
        # calibration records it. When the key is absent the size check must
        # be skipped, not failed.
        assert "marker_width_px" not in CALIB
        ok, reason = check_plausibility(detection(box=(900, 270, 400, 60)), CALIB, 1.0, 1.0)
        assert ok is True
        assert reason is None

    def test_degenerate_calibration_is_rejected(self):
        calib = dict(CALIB, y_closed=300, y_open=300)
        ok, reason = check_plausibility(detection(datum_y=300), calib, 1.0, 1.0)
        assert ok is False
        assert reason == "degenerate_calibration"

    def test_inverted_calibration_is_rejected(self):
        # y_open recorded *above* y_closed: travel and margin go negative and
        # the band is empty, so every detection would be rejected as
        # out_of_travel — a config error misreported as a camera problem.
        calib = dict(CALIB, y_closed=180, y_open=453)
        ok, reason = check_plausibility(detection(datum_y=300), calib, 1.0, 1.0)
        assert ok is False
        assert reason == "degenerate_calibration"


class ArucoDatumTests(unittest.TestCase):
    def test_aruco_branch_reports_centre_y_datum(self):
        """The ArUco branch must report the marker's vertical centre as datum_y,
        not the box top edge."""
        import cv2

        from backend.vision import detector

        # generateImageMarker is OpenCV 5's name for the old drawMarker.
        marker = cv2.aruco.generateImageMarker(
            cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_4X4_50), 0, 200
        )
        frame = np.full((1296, 2304, 3), 255, np.uint8)
        top_y, left_x = 250, 900
        frame[top_y : top_y + 200, left_x : left_x + 200] = cv2.cvtColor(
            marker, cv2.COLOR_GRAY2BGR
        )

        with mock.patch.object(
            detector, "load_calibration", return_value=dict(CALIB)
        ):
            result = detector.detect_garage_status(frame)

        assert result["tag_detected"] is True
        assert result["valid"] is True
        assert result["rejection_reason"] is None
        box = result["marker_box"]
        centre_y = box[1] + box[3] / 2.0
        # datum_y tracks the box centre (sub-pixel corner refinement aside),
        # and is clearly not the top edge.
        assert abs(result["datum_y"] - centre_y) <= 3
        assert result["datum_y"] != box[1]


class DetectGarageStatusTests(unittest.TestCase):
    def test_invalid_detection_has_no_position(self):
        """A miss must yield open_percent=None — never the old fabricated
        100% 'door is open'."""
        from backend.vision import detector

        frame = np.full((1296, 2304, 3), 255, np.uint8)  # blank: no marker
        with mock.patch.object(
            detector, "load_calibration", return_value=dict(CALIB)
        ):
            result = detector.detect_garage_status(frame)

        assert result["valid"] is False
        assert result["open_percent"] is None
        assert result["status"] == "UNKNOWN"
        assert result["is_closed"] is False
        assert result["is_open"] is False

    def test_rejected_detection_reports_out_of_travel(self):
        """End-to-end rejection wiring: a marker below the calibrated travel
        band is rejected, and a rejected detection carries no position."""
        from backend.vision import detector

        # CALIB: y_closed=453, margin=0.15*273=40.95 -> valid band ends at
        # 493.95. A marker centred near y=550 sits below the band.
        frame = frame_with_marker(top_y=450)
        with mock.patch.object(
            detector, "load_calibration", return_value=dict(CALIB)
        ):
            result = detector.detect_garage_status(frame)

        assert result["tag_detected"] is True
        assert result["valid"] is False
        assert result["rejection_reason"] == "out_of_travel"
        assert result["open_percent"] is None


class _FakeFrame:
    """Minimal ndarray stand-in: both CLOSED calibrators read only img.shape[:2]."""

    shape = (1296, 2304, 3)


def import_web_dashboard():
    """Import backend.web.web_dashboard, standing in for the absent web stack.

    The dashboard module constructs its FastAPI app and registers every route
    at import time, so without fastapi/uvicorn the import fails before any
    handler is reachable. The stand-ins are installed only when the real
    packages are missing, and the route decorators return the decorated
    function so the handler under test stays a plain module attribute.
    """
    import importlib.util
    import sys
    import types

    # find_spec probes availability without importing, so the web stack is
    # only stubbed when it is genuinely absent from the interpreter.
    if importlib.util.find_spec("fastapi") and importlib.util.find_spec("uvicorn"):
        from backend.web import web_dashboard

        return web_dashboard

    def _route(*a, **k):
        def deco(fn):
            return fn

        return deco

    class _App:
        get = post = put = delete = websocket = _route

        def mount(self, *a, **k):
            pass

        def add_middleware(self, *a, **k):
            pass

        def __getattr__(self, name):
            if name.startswith("_"):
                raise AttributeError(name)
            return lambda *a, **k: None

    class Request:
        pass

    class WebSocket:
        pass

    class WebSocketDisconnect(Exception):
        pass

    class JSONResponse:
        def __init__(self, status_code=200, content=None, **k):
            self.status_code = status_code
            self.content = content

    def _stub_module(name, **members):
        """A real ModuleType whose members are loaded from a mapping."""
        mod = types.ModuleType(name)
        mod.__dict__.update(members)
        return mod

    responses_mod = _stub_module(
        "fastapi.responses",
        JSONResponse=JSONResponse,
        Response=JSONResponse,
        FileResponse=JSONResponse,
    )
    staticfiles_mod = _stub_module(
        "fastapi.staticfiles", StaticFiles=lambda *a, **k: None
    )
    fastapi_mod = _stub_module(
        "fastapi",
        FastAPI=lambda *a, **k: _App(),
        Request=Request,
        WebSocket=WebSocket,
        WebSocketDisconnect=WebSocketDisconnect,
        responses=responses_mod,
        staticfiles=staticfiles_mod,
    )
    uvicorn_mod = _stub_module(
        "uvicorn", Server=type("Server", (), {}), Config=type("Config", (), {})
    )

    sys.modules["fastapi"] = fastapi_mod
    sys.modules["fastapi.responses"] = responses_mod
    sys.modules["fastapi.staticfiles"] = staticfiles_mod
    sys.modules["uvicorn"] = uvicorn_mod

    from backend.web import web_dashboard

    return web_dashboard


class _RecordingClient:
    """MQTT client stand-in that captures published payloads."""

    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0):
        self.published.append((topic, payload))


class CalibrationRecordsMarkerWidthTests(unittest.TestCase):
    """Both CLOSED calibrators must record the detected marker width.

    detector.check_plausibility compares each detection box width against
    calib["marker_width_px"] to reject implausible_size, but nothing wrote
    that key, so the check was dead: the key stayed None and the branch was
    skipped for every detection. These tests exercise the real dict
    construction in each CLOSED path and assert on what is handed to
    save_calibration, not on a dict literal.

    The OPEN paths are deliberately excluded: a width measured at a different
    point in the door's travel is the wrong reference for this check.
    """

    MARKER = {
        "id": 0,
        "center_x": 900,
        "center_y": 450,
        "width": 200,
        "height": 200,
    }

    def test_script_calibrate_closed_records_marker_width(self):
        """backend/scripts/calibrate.py CLOSED path records the marker width."""
        from backend.scripts import calibrate

        saved = []
        with mock.patch.object(
            calibrate, "capture_frame", return_value=(_FakeFrame(), "snap.jpg")
        ), mock.patch.object(
            calibrate, "locate_marker", return_value=dict(self.MARKER)
        ), mock.patch.object(
            calibrate, "save_calibration", side_effect=lambda u: saved.append(u)
        ):
            calibrate.calibrate_closed()

        # save_calibration must have run at all: without this the assertions
        # below would pass vacuously on an empty list.
        assert len(saved) == 1, f"expected one save_calibration call, got {saved}"
        assert saved[0]["marker_width_px"] == self.MARKER["width"]
        # Unconditional, unlike tag_panel which is only added when requested.
        assert "tag_panel" not in saved[0]

    def test_mqtt_calibrate_closed_records_marker_width(self):
        """backend/mqtt/calibration.py CLOSED path records the marker width."""
        from backend.mqtt import calibration

        saved = []
        client = _RecordingClient()
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()

        with mock.patch.object(
            calibration, "take_snapshot", return_value="snap.jpg"
        ), mock.patch.object(
            calibration, "cv2", fake_cv2
        ), mock.patch.object(
            calibration, "find_aruco_marker", return_value=dict(self.MARKER)
        ), mock.patch.object(
            calibration, "save_calibration", side_effect=lambda u: saved.append(u)
        ):
            calibration.calibrate_closed(client, "http://hook", mock.Mock())

        # calibrate_closed wraps its whole body in `except Exception` and
        # reports failure over MQTT, so a broken stub here would otherwise be
        # swallowed and this test would pass for the wrong reason.
        assert len(saved) == 1, f"handler did not reach save_calibration: {saved}"
        assert client.published, "handler published no result"
        assert json.loads(client.published[0][1])["success"] is True, client.published
        assert saved[0]["marker_width_px"] == self.MARKER["width"]

    def test_dashboard_capture_closed_records_marker_width(self):
        """backend/web/web_dashboard.py capture-closed records the marker width.

        The endpoint delegates to the shared compute_closed_updates, so the
        marker stub is pinned on the calibration module (where the helper
        looks it up), not on the web module.
        """
        from backend.mqtt import calibration

        web = import_web_dashboard()

        saved = []
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()

        with mock.patch.object(
            web, "take_snapshot", return_value="snap.jpg"
        ), mock.patch.object(
            web, "cv2", fake_cv2
        ), mock.patch.object(
            calibration, "find_aruco_marker", return_value=dict(self.MARKER)
        ), mock.patch.object(
            web, "save_calibration", side_effect=lambda u: saved.append(u)
        ), mock.patch.object(
            web, "detect_garage_status", return_value={}
        ), mock.patch.object(
            web, "GLOBAL_STATE", mock.Mock()
        ):
            result = web.capture_closed_endpoint()

        # capture_closed_endpoint swallows every exception into a JSONResponse,
        # so a broken stub would otherwise hide behind an empty `saved`.
        # The success path returns a plain dict; anything else means the
        # handler took its failure branch.
        assert isinstance(result, dict), f"handler did not return a dict: {result}"
        assert result["success"] is True, result
        assert len(saved) == 1, f"handler did not reach save_calibration: {saved}"
        assert saved[0]["marker_width_px"] == self.MARKER["width"]


class DetectionSmootherHoldTests(unittest.TestCase):
    """The smoother's grace-window hold must only ever hold valid detections.

    A rejected detection (marker seen but out of travel: tag_detected=True,
    valid=False, open_percent=None) must not poison ``_last_good`` with a
    None position, or every subsequent genuine miss inside the grace window
    holds None instead of the last real position.
    """

    def test_rejected_detection_does_not_poison_hold_buffer(self):
        from backend.vision import detector

        valid = {
            "tag_detected": True,
            "valid": True,
            "rejection_reason": None,
            "open_percent": 42,
            "inference_ms": 1.0,
            "lowlight": False,
            "annotated_path": None,
        }
        rejected = {
            "tag_detected": True,
            "valid": False,
            "rejection_reason": "out_of_travel",
            "open_percent": None,
            "inference_ms": 1.0,
            "lowlight": False,
            "annotated_path": None,
        }
        miss = {
            "tag_detected": False,
            "valid": False,
            "rejection_reason": None,
            "open_percent": None,
            "inference_ms": 1.0,
            "lowlight": False,
            "annotated_path": None,
        }

        smoother = detector.DetectionSmoother(miss_threshold=4)
        with mock.patch.object(
            detector, "detect_garage_status", side_effect=[valid, rejected, miss]
        ):
            first = smoother.run("frame")
            second = smoother.run("frame")
            held = smoother.run("frame")

        assert first["open_percent"] == 42
        assert first["smoothed"] is False
        # The rejected frame routes into the miss path: it holds the last
        # valid position rather than passing its own None through.
        assert second["open_percent"] == 42
        assert second["smoothed"] is True
        # A genuine miss inside the grace window still holds the last real
        # position — the regression this test guards.
        assert held["open_percent"] == 42
        assert held["smoothed"] is True


class DeadTemplatePathTests(unittest.TestCase):
    def test_dead_template_path_is_gone(self):
        """The unreachable template matcher must be fully deleted."""
        from backend.vision import detector

        for name in (
            "get_prescaled_bank",
            "get_cached_template",
            "verify_tag_color",
            "_TEMPLATE_CACHE",
            "_PRESCALED_BANK",
        ):
            assert not hasattr(detector, name), f"{name} still exists"

    def test_detect_garage_status_still_returns_all_keys(self):
        """Deleting the template branch must not change the return contract."""
        from pathlib import Path

        from backend.vision import detector

        # Anchor to the repo root so the check runs from any cwd, and fall
        # back to a synthetic frame on fresh clones (snapshots/ is untracked)
        # so the contract never silently skips.
        snapshot = Path(__file__).resolve().parents[1] / "snapshots" / "ha_live.jpg"
        if snapshot.exists():
            result = detector.detect_garage_status(str(snapshot))
        else:
            result = detector.detect_garage_status(
                np.full((1296, 2304, 3), 255, np.uint8)
            )

        expected_keys = {
            "status",
            "open_percent",
            "is_closed",
            "is_open",
            "confidence",
            "inference_ms",
            "tag_detected",
            "tracking_mode",
            "y_pos",
            "marker_box",
            "annotated_path",
            "lowlight",
            "y_closed",
            "y_open",
            "tag_panel",
            "valid",
            "rejection_reason",
            "datum_y",
        }
        missing = expected_keys - set(result)
        assert not missing, f"missing keys: {missing}"


class CalibrationPersistenceTests(unittest.TestCase):
    """Calibration reads degrade loudly; writes never tear.

    A corrupt calibration.json must not silently replace a working ruler:
    load_calibration falls back to the last successfully parsed cache (or
    defaults at cold start) with a loud stderr warning, at most once per
    distinct file mtime, because bridge._refresh_calibration() calls it
    every frame. Writes go through write_json_atomic so a concurrent
    reader never observes a half-written file.
    """

    def _use_temp_calibration(self) -> Path:
        """Point CALIBRATION_FILE at a fresh temp path and reset detector state.

        Mirrors tests/test_bridge_controls.py:_bridge_with_temp_calibration:
        the detector's module cache is global, so it is cleared before the
        test runs and again on cleanup so no other suite inherits our state.
        """
        from backend.vision import detector

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        calib_file = Path(tmp.name) / "calibration.json"
        env_patch = mock.patch.dict(os.environ, {"CALIBRATION_FILE": str(calib_file)})
        env_patch.start()
        self.addCleanup(env_patch.stop)

        def reset_detector_state():
            detector._CALIBRATION_CACHE.clear()
            detector._CALIBRATION_MTIME = 0.0
            detector._CALIBRATION_WARNED_MTIME = 0.0

        reset_detector_state()
        self.addCleanup(reset_detector_state)
        return calib_file

    @staticmethod
    def _bump_mtime(calib_file: Path) -> None:
        """Move the mtime forward so the cache cannot short-circuit the read.

        Without this, a rewrite within the same mtime tick would be treated
        as "cache still fresh" and the corrupt-read path would never run.
        """
        st = calib_file.stat().st_mtime
        os.utime(calib_file, (st + 10, st + 10))

    def test_missing_calibration_returns_defaults(self):
        from backend.vision import detector

        self._use_temp_calibration()  # no file written
        calib = detector.load_calibration()
        assert calib["y_closed"] == detector.DEFAULT_CALIBRATION["y_closed"]

    def test_corrupt_calibration_keeps_last_known_good(self):
        from backend.vision import detector

        calib_file = self._use_temp_calibration()
        detector.save_calibration({"y_closed": 500})
        assert detector.load_calibration()["y_closed"] == 500

        calib_file.write_text("{bad")
        self._bump_mtime(calib_file)
        with contextlib.redirect_stderr(io.StringIO()):
            calib = detector.load_calibration()
        # A corrupt file must not silently replace a working ruler: the last
        # successfully parsed value wins over the default.
        assert calib["y_closed"] == 500
        assert calib["y_closed"] != detector.DEFAULT_CALIBRATION["y_closed"]

    def test_json_list_calibration_is_treated_as_corrupt(self):
        """read_json_strict returns whatever json.load parses, so a valid
        JSON list passes through despite the -> dict annotation. A
        non-mapping result must take the corrupt path: merged.update([])
        would otherwise succeed and silently downgrade to defaults."""
        from backend.vision import detector

        calib_file = self._use_temp_calibration()
        detector.save_calibration({"y_closed": 500})
        assert detector.load_calibration()["y_closed"] == 500

        calib_file.write_text("[]")
        self._bump_mtime(calib_file)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            calib = detector.load_calibration()
        assert calib["y_closed"] == 500, "a JSON list must take the corrupt path"
        assert stderr.getvalue().strip(), "corrupt file must warn loudly"

    def test_corrupt_calibration_at_startup_falls_back_loudly(self):
        """Review Focus #3: a corrupt file with a cold cache (process start)
        must fall back to defaults with a loud error, not crash or silently
        use a wrong ruler."""
        from backend.vision import detector

        calib_file = self._use_temp_calibration()
        calib_file.write_text("{bad")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            calib = detector.load_calibration()
        assert calib["y_closed"] == detector.DEFAULT_CALIBRATION["y_closed"]
        assert stderr.getvalue().strip(), "startup fallback must be loud"

    def test_corrupt_calibration_warns_once_per_mtime(self):
        from backend.vision import detector

        calib_file = self._use_temp_calibration()
        calib_file.write_text("{bad")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            detector.load_calibration()
            detector.load_calibration()  # _refresh_calibration() runs every frame
        lines = [line for line in stderr.getvalue().splitlines() if line.strip()]
        # A persistently corrupt file must not spam stderr: at most one
        # warning per distinct mtime.
        assert len(lines) == 1, f"expected exactly one warning line, got {lines}"

    def test_save_calibration_writes_atomically(self):
        from backend.vision import detector

        calib_file = self._use_temp_calibration()
        detector.save_calibration({"y_closed": 500})
        # The published file parses as JSON...
        assert json.loads(calib_file.read_text())["y_closed"] == 500
        # ...and no temp-file debris is left next to it.
        assert not list(calib_file.parent.glob("*.tmp")), "temp file left behind"


if __name__ == "__main__":
    unittest.main()
