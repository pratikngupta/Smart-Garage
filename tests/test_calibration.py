# tests/test_calibration.py
"""backend/mqtt/calibration.py handlers must fail cleanly, never fabricate.

calibrate_open used to invent y_open = max(180, y_closed - 550) when the
ArUco marker was not visible, and divide by a hardcoded 1296.0 instead of
the real frame height. Both handlers wrote snapshots to ha_live.jpg,
racing the tracking loop. These tests pin the corrected behavior.
"""
import json
import unittest
from unittest import mock

import requests

from backend.mqtt import calibration


class _RecordingClient:
    """MQTT client stand-in that captures published payloads."""

    def __init__(self):
        self.published = []

    def publish(self, topic, payload, qos=0):
        self.published.append((topic, payload))


class _FakeFrame:
    """Minimal ndarray stand-in with a configurable frame height."""

    def __init__(self, height=1296, width=2304):
        self.shape = (height, width, 3)


def _result(client, index=0):
    """Decode the JSON payload of the nth message the client published."""
    assert client.published, "handler published no result"
    return json.loads(client.published[index][1])


class CalibrateOpenTests(unittest.TestCase):
    """calibrate_open must fail cleanly and use the real frame height."""

    def setUp(self):
        self.client = _RecordingClient()
        self.saved = []
        self.take_snapshot = mock.Mock(return_value="snap.jpg")
        self.cv2 = mock.Mock()
        self.find_marker = mock.Mock()
        self.save = mock.Mock(side_effect=lambda u: self.saved.append(u))

        patches = [
            mock.patch.object(calibration, "take_snapshot", self.take_snapshot),
            mock.patch.object(calibration, "cv2", self.cv2),
            mock.patch.object(calibration, "find_aruco_marker", self.find_marker),
            mock.patch.object(calibration, "save_calibration", self.save),
            # y_closed is only read for the travel log line; pin it so the
            # test never touches the repo's real calibration.json.
            mock.patch.object(calibration, "load_calibration", return_value={"y_closed": 796}),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_calibrate_open_without_marker_publishes_failure(self):
        """No marker visible: publish success False and save nothing.

        The old code fabricated y_open = max(180, y_closed - 550) and wrote
        it as a calibration baseline, so the door state misreported.
        """
        self.cv2.imread.return_value = _FakeFrame()
        self.find_marker.return_value = None

        calibration.calibrate_open(self.client, "http://hook", mock.Mock())

        result = _result(self.client)
        assert result["success"] is False, result
        assert result["action"] == "calibrate_open", result
        assert self.save.call_count == 0, f"save_calibration called: {self.saved}"
        assert self.saved == [], self.saved

    def test_calibrate_open_uses_actual_frame_height(self):
        """corridor_y_min_ratio divides by the real frame height, not 1296.0."""
        frame_height = 800
        y_open = 400
        self.cv2.imread.return_value = _FakeFrame(height=frame_height)
        self.find_marker.return_value = {
            "id": 0,
            "center_x": 900,
            "center_y": y_open,
            "width": 200,
            "height": 200,
        }

        calibration.calibrate_open(self.client, "http://hook", mock.Mock())

        # 400/800 - 0.05 = 0.45. The old 1296.0 divisor gave 0.259.
        expected_ratio = max(0.05, round(y_open / float(frame_height) - 0.05, 3))
        assert len(self.saved) == 1, f"expected one save_calibration call: {self.saved}"
        assert self.saved[0]["corridor_y_min_ratio"] == expected_ratio, self.saved
        assert self.saved[0]["corridor_y_min_ratio"] == 0.45, self.saved
        assert self.saved[0]["y_open"] == y_open, self.saved
        assert _result(self.client)["success"] is True, self.client.published


class CalibrateClosedSanityTests(unittest.TestCase):
    """calibrate_closed must sanity-check the detected marker."""

    def test_calibrate_closed_rejects_nonpositive_marker_width(self):
        """Width 0 is a garbage detection: publish success False, save nothing."""
        saved = []
        client = _RecordingClient()
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()
        marker = {
            "id": 0,
            "center_x": 900,
            "center_y": 450,
            "width": 0,
            "height": 0,
        }

        with mock.patch.object(calibration, "take_snapshot", return_value="snap.jpg"), \
             mock.patch.object(calibration, "cv2", fake_cv2), \
             mock.patch.object(calibration, "find_aruco_marker", return_value=marker), \
             mock.patch.object(calibration, "save_calibration", side_effect=lambda u: saved.append(u)):
            calibration.calibrate_closed(client, "http://hook", mock.Mock())

        result = _result(client)
        assert result["success"] is False, result
        assert result["action"] == "calibrate_closed", result
        assert len(saved) == 0, f"save_calibration called: {saved}"


class DedicatedSnapshotFilenameTests(unittest.TestCase):
    """Both handlers must write to ha_calibrate.jpg, not the tracking loop's file."""

    def test_handlers_use_dedicated_snapshot_filename(self):
        take = mock.Mock(return_value="snap.jpg")
        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()
        marker = {
            "id": 0,
            "center_x": 900,
            "center_y": 450,
            "width": 200,
            "height": 200,
        }

        with mock.patch.object(calibration, "take_snapshot", take), \
             mock.patch.object(calibration, "cv2", fake_cv2), \
             mock.patch.object(calibration, "find_aruco_marker", return_value=marker), \
             mock.patch.object(calibration, "save_calibration"), \
             mock.patch.object(calibration, "load_calibration", return_value={"y_closed": 796}):
            calibration.calibrate_closed(_RecordingClient(), "http://hook", mock.Mock())
            calibration.calibrate_open(_RecordingClient(), "http://hook", mock.Mock())

        assert take.call_count == 2, take.call_args_list
        for call in take.call_args_list:
            assert call.kwargs.get("custom_filename") == "ha_calibrate.jpg", call


class SnapshotRetryTests(unittest.TestCase):
    """A transient snapshot failure must be retried, not fail the calibration."""

    def test_calibrate_snapshot_retries_a_transient_failure(self):
        """First fetch times out: retry once, then complete the calibration.

        The handler used to let any snapshot exception fail the whole
        calibration on the first blip, even though a timeout says nothing
        about the marker or the baseline.
        """
        client = _RecordingClient()
        fetches = []

        def flaky_snapshot(**kwargs):
            fetches.append(kwargs)
            if len(fetches) == 1:
                raise requests.exceptions.Timeout("read timed out")
            return "snap.jpg"

        fake_cv2 = mock.Mock()
        fake_cv2.imread.return_value = _FakeFrame()
        marker = {
            "id": 0,
            "center_x": 900,
            "center_y": 450,
            "width": 200,
            "height": 200,
        }

        with mock.patch.object(calibration, "take_snapshot", side_effect=flaky_snapshot) as take, \
             mock.patch.object(calibration, "cv2", fake_cv2), \
             mock.patch.object(calibration, "find_aruco_marker", return_value=marker) as find_marker, \
             mock.patch.object(calibration, "save_calibration"), \
             mock.patch("time.sleep"):
            calibration.calibrate_closed(client, "http://hook", mock.Mock())

        assert take.call_count == 2, take.call_args_list
        assert find_marker.call_count == 1, find_marker.call_args_list
        result = _result(client)
        assert result["success"] is True, result


if __name__ == "__main__":
    unittest.main()
