# tests/test_resilience_persistence.py
import json
import tempfile
import unittest
from pathlib import Path

from backend.resilience.persistence import read_json_strict, write_json_atomic


class PersistenceTests(unittest.TestCase):
    def test_write_then_read_roundtrips(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"
            write_json_atomic(p, {"y_closed": 796})
            assert read_json_strict(p) == {"y_closed": 796}

    def test_missing_file_raises_filenotfound(self):
        with tempfile.TemporaryDirectory() as d, self.assertRaises(FileNotFoundError):
            read_json_strict(Path(d) / "nope.json")

    def test_corrupt_file_raises_jsondecodeerror(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"
            p.write_text("{not json")
            with self.assertRaises(json.JSONDecodeError):
                read_json_strict(p)

    def test_atomic_write_leaves_no_temp_file_and_no_partial(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cal.json"
            write_json_atomic(p, {"a": 1})
            # Only cal.json exists afterwards; no stray temp file.
            assert [f.name for f in Path(d).iterdir()] == ["cal.json"]
