# tests/test_snapshot.py
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from backend.vision import snapshot


def _resp(content, content_type):
    r = mock.Mock()
    r.content = content
    r.headers = {"Content-Type": content_type}
    r.raise_for_status = mock.Mock()
    return r


class SnapshotImageGateTests(unittest.TestCase):
    def test_non_image_body_raises_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            sess = mock.Mock()
            sess.get.return_value = _resp(b"<html>err</html>", "text/html")
            with self.assertRaises(RuntimeError):
                snapshot.take_snapshot(
                    base_url="http://x/ep",
                    output_dir=d,
                    custom_filename="f.jpg",
                    session=sess,
                )
            assert list(Path(d).glob("*.jpg")) == []  # Review Focus #5

    def test_valid_jpeg_is_written(self):
        with tempfile.TemporaryDirectory() as d:
            sess = mock.Mock()
            sess.get.return_value = _resp(
                b"\xff\xd8\xff jpg", "application/octet-stream"
            )
            p = snapshot.take_snapshot(
                base_url="http://x/ep",
                output_dir=d,
                custom_filename="f.jpg",
                session=sess,
            )
            assert Path(p).exists()


if __name__ == "__main__":
    unittest.main()
