# tests/test_scripts_calibrate.py
"""backend/scripts/calibrate.py calibrate_open must fail cleanly, never fabricate.

The CLI calibrator used to invent y_open = max(180, y_closed - 550) when the
ArUco marker was not visible, and divided by a hardcoded 1296.0 instead of
the real frame height. These tests pin the corrected behavior (the same fix
as backend/mqtt/calibration.py; see tests/test_calibration.py).
"""
import contextlib
import io
import unittest
from unittest import mock

from backend.scripts import calibrate


class _FakeFrame:
    """Minimal ndarray stand-in with a configurable frame height."""

    def __init__(self, height=1296, width=2304):
        self.shape = (height, width, 3)


class CalibrateOpenTests(unittest.TestCase):
    """calibrate_open must raise when the tag is missing and use real height."""

    def setUp(self):
        self.saved = []
        self.capture = mock.Mock(return_value=(_FakeFrame(), "snap.jpg"))
        self.locate = mock.Mock()
        self.save = mock.Mock(side_effect=lambda u: self.saved.append(u))

        patches = [
            mock.patch.object(calibrate, "capture_frame", self.capture),
            mock.patch.object(calibrate, "locate_marker", self.locate),
            mock.patch.object(calibrate, "save_calibration", self.save),
            # y_closed is only read for the travel log line; pin it so the
            # test never touches the repo's real calibration.json.
            mock.patch.object(
                calibrate, "load_calibration", return_value={"y_closed": 796}
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def test_calibrate_open_without_marker_raises_and_saves_nothing(self):
        """No marker visible and no manual limit: raise, save nothing.

        The old code fabricated y_open = max(180, y_closed - 550) and wrote
        it as a calibration baseline, so the door state misreported.
        """
        self.locate.return_value = None

        with contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(RuntimeError) as ctx:
            calibrate.calibrate_open()

        assert "y_open_manual" in str(ctx.exception), ctx.exception
        assert self.save.call_count == 0, f"save_calibration called: {self.saved}"
        assert self.saved == [], self.saved

    def test_calibrate_open_uses_actual_frame_height(self):
        """corridor_y_min_ratio divides by the real frame height, not 1296.0."""
        frame_height = 800
        y_open = 400
        self.capture.return_value = (_FakeFrame(height=frame_height), "snap.jpg")
        self.locate.return_value = {
            "id": 0,
            "center_x": 900,
            "center_y": y_open,
            "width": 200,
            "height": 200,
        }

        with contextlib.redirect_stdout(io.StringIO()):
            calibrate.calibrate_open()

        # 400/800 - 0.05 = 0.45. The old 1296.0 divisor gave 0.259.
        expected_ratio = max(0.05, round(y_open / float(frame_height) - 0.05, 3))
        assert len(self.saved) == 1, f"expected one save_calibration call: {self.saved}"
        assert self.saved[0]["corridor_y_min_ratio"] == expected_ratio, self.saved
        assert self.saved[0]["corridor_y_min_ratio"] == 0.45, self.saved
        assert self.saved[0]["y_open"] == y_open, self.saved


if __name__ == "__main__":
    unittest.main()
