"""Atomic, fail-loud JSON persistence.

write_json_atomic stages the data in a temp file in the target directory,
fsyncs it, then moves it into place with os.replace(). The rename is atomic
on POSIX, so a concurrent reader sees either the previous file or the
complete new file, never a half-written one. Readers must never observe a
partial file: the tracking loop reads calibration while MQTT handlers and
CLI scripts write it, and a torn read would fabricate state.

read_json_strict is the matching fail-loud read. FileNotFoundError (missing,
correct for a first run) and json.JSONDecodeError / OSError (present but
corrupt or unreadable) propagate unchanged, so the caller (the detector)
decides between defaults and last-known-good instead of this module
silently substituting data.
"""

import errno
import json
import os
import tempfile
from pathlib import Path


def write_json_atomic(path: str | Path, data: dict) -> None:
    """Write data as JSON to path via temp file + os.replace(); never partial.

    indent=2 and utf-8 match the existing calibration.json format so the
    file stays human-editable after callers migrate onto this helper.
    Falls back to in-place write + fsync on EBUSY (single-file Docker bind
    mounts cannot be replaced via POSIX rename).
    """
    path = Path(path)
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, delete=False, suffix=".tmp", mode="w", encoding="utf-8"
        ) as tmp:
            tmp_name = tmp.name
            json.dump(data, tmp, indent=2)
            tmp.flush()
            os.fsync(tmp.fileno())
        try:
            # Data is durably on disk; the rename publishes it atomically.
            os.replace(tmp_name, path)
        except OSError as err:
            if err.errno != errno.EBUSY:
                raise
            # Single-file bind mount (e.g. Docker ./calibration.json:/app/calibration.json):
            # rename() returns EBUSY, so overwrite in place and remove the temp file.
            with open(path, "w", encoding="utf-8") as dst:
                json.dump(data, dst, indent=2)
                dst.flush()
                os.fsync(dst.fileno())
            os.unlink(tmp_name)
    except BaseException:
        # Nothing was renamed into place: drop the temp file so no debris
        # is left next to the target.
        if tmp_name is not None and os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def read_json_strict(path: str | Path) -> dict:
    """Parse the JSON file at path, letting every failure propagate unchanged."""
    with open(path, encoding="utf-8") as f:
        return json.load(f)
