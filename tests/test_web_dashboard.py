# tests/test_web_dashboard.py
"""Web dashboard calibration endpoints must share the calibration helpers.

web_dashboard.py used to reimplement the capture/corridor math inline:
capture-open fabricated y_open = max(180, y_closed - 550) when no marker was
visible, divided by a hardcoded 1296.0 instead of the real frame height, the
capture/scan endpoints wrote the tracking loop's ha_live.jpg, and /api/trigger
blocked the server thread on a 5s Home Assistant POST. These tests pin the
migrated behavior.
"""
import json
import os
import threading
import time
import unittest
from unittest import mock

from tests.test_detector import import_web_dashboard


class _FakeFrame:
    """Minimal ndarray stand-in with a configurable frame height."""

    def __init__(self, height=1296, width=2304):
        self.shape = (height, width, 3)


MARKER = {
    "id": 0,
    "center_x": 900,
    "center_y": 450,
    "width": 200,
    "height": 200,
}


def _payload(result):
    """Decode a handler result: plain dict as-is, JSONResponse via its body.

    The stubbed-fastapi JSONResponse exposes .content while the real one
    exposes .body, so both shapes are handled.
    """
    if isinstance(result, dict):
        return result
    if hasattr(result, "body"):
        return json.loads(result.body)
    return result.content


class CaptureOpenTests(unittest.TestCase):
    """capture-open must fail cleanly on a missing marker and use the real
    frame height — no fabrication, no hardcoded 1296.0 divisor."""

    def _run_capture_open(self, frame_height, marker):
        web = import_web_dashboard()
        from backend.mqtt import calibration

        saved = []
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame(height=frame_height)

        with mock.patch.object(
            web, "take_snapshot", return_value="snap.jpg"
        ), mock.patch.object(
            web, "cv2", fake_cv2
        ), mock.patch.object(
            # The endpoint's own lookup (pre-migration seam) and the shared
            # compute helper's lookup (post-migration seam) are both pinned so
            # the test drives one marker regardless of which path runs.
            web, "find_aruco_marker", return_value=marker
        ), mock.patch.object(
            calibration, "find_aruco_marker", return_value=marker
        ), mock.patch.object(
            web, "save_calibration", side_effect=lambda u: saved.append(u)
        ), mock.patch.object(
            web, "load_calibration", return_value={"y_closed": 796}
        ), mock.patch.object(
            web, "detect_garage_status", return_value={}
        ), mock.patch.object(
            web, "GLOBAL_STATE", mock.Mock()
        ):
            result = web.capture_open_endpoint()

        return result, saved

    def test_capture_open_no_marker_returns_failure_and_saves_nothing(self):
        """No marker visible: success False, nothing saved.

        The old code fabricated y_open = max(180, y_closed - 550) and wrote
        it as a calibration baseline.
        """
        result, saved = self._run_capture_open(frame_height=1296, marker=None)

        payload = _payload(result)
        assert payload["success"] is False, payload
        assert saved == [], f"save_calibration called: {saved}"

    def test_capture_open_uses_actual_frame_height(self):
        """corridor_y_min_ratio divides by the real frame height, not 1296.0."""
        frame_height = 800
        y_open = 400
        marker = dict(MARKER, center_y=y_open)

        result, saved = self._run_capture_open(
            frame_height=frame_height, marker=marker
        )

        payload = _payload(result)
        assert payload["success"] is True, payload
        # 400/800 - 0.05 = 0.45. The old 1296.0 divisor gave 0.259.
        expected_ratio = max(0.05, round(y_open / float(frame_height) - 0.05, 3))
        assert len(saved) == 1, f"expected one save_calibration call: {saved}"
        assert saved[0]["corridor_y_min_ratio"] == expected_ratio, saved
        assert saved[0]["corridor_y_min_ratio"] == 0.45, saved
        assert saved[0]["y_open"] == y_open, saved


class DedicatedSnapshotFilenameTests(unittest.TestCase):
    """Web captures and scans must not race the tracking loop's ha_live.jpg."""

    def test_capture_and_scan_use_a_dedicated_snapshot_filename(self):
        web = import_web_dashboard()
        from backend.mqtt import calibration

        take = mock.Mock(return_value="snap.jpg")
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()

        with mock.patch.object(web, "take_snapshot", take), mock.patch.object(
            web, "cv2", fake_cv2
        ), mock.patch.object(
            web, "find_aruco_marker", return_value=dict(MARKER)
        ), mock.patch.object(
            calibration, "find_aruco_marker", return_value=dict(MARKER)
        ), mock.patch.object(
            web, "save_calibration"
        ), mock.patch.object(
            web, "detect_garage_status", return_value={}
        ), mock.patch.object(
            web, "GLOBAL_STATE", mock.Mock()
        ):
            web.capture_closed_endpoint()
            web.capture_open_endpoint()
            web.scan_endpoint()

        assert take.call_count == 3, take.call_args_list
        for call in take.call_args_list:
            filename = call.kwargs.get("custom_filename")
            assert filename is not None, call
            assert filename != "ha_live.jpg", (
                f"web capture raced the tracking loop's frame: {call}"
            )


class TriggerEndpointTests(unittest.TestCase):
    """/api/trigger must return without blocking on Home Assistant."""

    def test_trigger_endpoint_does_not_block_on_ha(self):
        web = import_web_dashboard()

        press_slept = threading.Event()
        press_started = threading.Event()

        def slow_post(*args, **kwargs):
            press_started.set()
            time.sleep(1.5)
            press_slept.set()
            return mock.Mock(status_code=200, text="OK")

        started = time.monotonic()
        with mock.patch.dict(
            os.environ,
            {
                "HA_URL": "http://ha.invalid",
                "HA_TOKEN": "token",
                "TRIGGER_FAST_POLL_DURATION": "1.0",
            },
        ), mock.patch(
            "requests.post", side_effect=slow_post
        ), mock.patch.object(
            web.GLOBAL_STATE, "trigger_fast_polling"
        ):
            result = web.trigger_endpoint()
            elapsed = time.monotonic() - started
            # The press really did run off-thread (not skipped): wait for it
            # to finish while the patch is still active, so the worker runs
            # against the fake post and the thread is idle before the test
            # ends. (elapsed is captured here too: the waits below keep the
            # patch open past the endpoint's return.)
            assert press_started.wait(timeout=5), "HA press never started"
            assert press_slept.wait(timeout=5), "HA press never completed"

        payload = _payload(result)
        # The endpoint returned promptly even though the HA POST sleeps 1.5s:
        # the press runs on the TaskRunner, not the server thread.
        assert elapsed < 1.0, f"endpoint blocked on HA for {elapsed:.2f}s"
        assert payload["success"] is True, payload


if __name__ == "__main__":
    unittest.main()
