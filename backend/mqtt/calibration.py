"""Live calibration handlers (CLOSED baseline & OPEN limit)."""
import json
import sys

import cv2
import requests

from backend.resilience.retry import retry_call
from backend.vision.detector import (
    find_aruco_marker,
    load_calibration,
    save_calibration,
)
from backend.vision.snapshot import take_snapshot

from .config import CALIBRATE_RESULT_TOPIC


def compute_closed_updates(img):
    """Pure marker→updates math for the CLOSED baseline and corridor.

    No I/O and no publishing: raises ValueError when no marker is found or a
    sanity check fails (0 <= center_y < frame_height, width > 0), because a
    garbage detection would poison the closed baseline. Uses the real frame
    size, so the ratios track whatever camera produced the frame.
    """
    marker = find_aruco_marker(img)
    if marker is None:
        raise ValueError(
            "No ArUco marker ID 0 found in frame for closed calibration"
        )

    h_img, w_img = img.shape[:2]
    cx = marker["center_x"]
    cy = marker["center_y"]
    tag_w = marker["width"]

    # A marker outside the frame or with a nonpositive width is a garbage
    # detection; writing it would poison the closed baseline.
    if not (0 <= cy < h_img) or tag_w <= 0:
        raise ValueError(
            "ArUco marker invalid for closed calibration "
            f"(center_y={cy}, frame_height={h_img}, width={tag_w})"
        )

    margin_px = max(250, int(tag_w * 4.0))
    x_min = max(0.05, round((cx - margin_px) / float(w_img), 3))
    x_max = min(0.95, round((cx + margin_px) / float(w_img), 3))
    y_max = min(0.98, round((cy + int(tag_w * 1.5)) / float(h_img), 3))

    return {
        "reference_resolution": [w_img, h_img],
        "y_closed": cy,
        "corridor_x_min_ratio": x_min,
        "corridor_x_max_ratio": x_max,
        "corridor_y_max_ratio": y_max,
        "door_frame_left": max(50, cx - int(tag_w * 8.0)),
        "door_frame_right": min(w_img - 50, cx + int(tag_w * 8.0)),
        "door_frame_floor": min(h_img - 20, cy + int(tag_w * 1.5)),
        "marker_width_px": tag_w,
    }


def compute_open_updates(img, calib):
    """Pure marker→updates math for the OPEN limit.

    No I/O and no publishing: raises ValueError when no marker is found
    (an undecodable frame counts as no marker), so a caller never fabricates
    a y_open baseline. corridor_y_min_ratio divides by the REAL frame height
    from img.shape[0], never a hardcoded 1296.0.

    ``calib`` is part of the plan's interface contract: callers pass their
    loaded calibration for symmetry, while the current OPEN computation
    derives everything from ``img`` — so it is intentionally not read here.
    """
    no_marker_msg = "No ArUco marker ID 0 found in frame for open calibration"
    if img is None:
        raise ValueError(no_marker_msg)
    marker = find_aruco_marker(img)
    if marker is None:
        raise ValueError(no_marker_msg)

    h_img = img.shape[0]
    y_open = marker["center_y"]

    return {
        "y_open": y_open,
        "corridor_y_min_ratio": max(0.05, round(y_open / float(h_img) - 0.05, 3)),
        "door_frame_header": y_open,
    }


def calibrate_closed(client, webhook_url: str, wake_event) -> None:
    """Captures frame, detects ArUco marker, updates closed baseline and corridor."""
    try:
        # A snapshot blip is transient: retry it before failing the whole
        # calibration. Anything else propagates to the handler's except.
        img_path = retry_call(
            lambda: take_snapshot(
                base_url=webhook_url,
                output_dir="snapshots",
                # Dedicated filename: ha_live.jpg is the tracking loop's frame
                # and must not race with a calibration capture.
                custom_filename="ha_calibrate.jpg",
                timeout=5,
            ),
            retry_on=lambda e: isinstance(
                e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
            ),
        )
        img = cv2.imread(str(img_path))
        if img is None:
            err_msg = "Camera snapshot read error during calibration"
            print(f"[!] {err_msg}", file=sys.stderr)
            client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": False, "error": err_msg, "action": "calibrate_closed"}),
                qos=1,
            )
            return

        try:
            updates = compute_closed_updates(img)
        except ValueError as err:
            print(f"[!] {err}", file=sys.stderr)
            client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": False, "error": str(err), "action": "calibrate_closed"}),
                qos=1,
            )
            return

        cy = updates["y_closed"]
        x_min = updates["corridor_x_min_ratio"]
        x_max = updates["corridor_x_max_ratio"]
        save_calibration(updates)
        print(f"[✓] Calibrated CLOSED baseline at Y={cy}px (corridor X: {x_min}-{x_max})", flush=True)

        client.publish(
            CALIBRATE_RESULT_TOPIC,
            json.dumps({"success": True, "action": "calibrate_closed", "y_closed": cy, "corridor_x": [x_min, x_max]}),
            qos=1,
        )
        wake_event.set()
    except Exception as err:
        print(f"[!] Error during closed calibration: {err}", file=sys.stderr)
        client.publish(
            CALIBRATE_RESULT_TOPIC,
            json.dumps({"success": False, "error": str(err), "action": "calibrate_closed"}),
            qos=1,
        )


def calibrate_open(client, webhook_url: str, wake_event) -> None:
    """Captures frame, detects ArUco marker, updates open baseline."""
    try:
        # A snapshot blip is transient: retry it before failing the whole
        # calibration. Anything else propagates to the handler's except.
        img_path = retry_call(
            lambda: take_snapshot(
                base_url=webhook_url,
                output_dir="snapshots",
                # Dedicated filename: ha_live.jpg is the tracking loop's frame
                # and must not race with a calibration capture.
                custom_filename="ha_calibrate.jpg",
                timeout=5,
            ),
            retry_on=lambda e: isinstance(
                e, (requests.exceptions.Timeout, requests.exceptions.ConnectionError)
            ),
        )
        img = cv2.imread(str(img_path))
        calib = load_calibration()
        y_closed = calib.get("y_closed", 796)

        # Never fabricate a baseline: an undecodable frame or a missing marker
        # is a clean calibration failure, not a made-up y_open.
        try:
            updates = compute_open_updates(img, calib)
        except ValueError as err:
            print(f"[!] {err}", file=sys.stderr)
            client.publish(
                CALIBRATE_RESULT_TOPIC,
                json.dumps({"success": False, "error": str(err), "action": "calibrate_open"}),
                qos=1,
            )
            return

        y_open = updates["y_open"]
        save_calibration(updates)
        print(f"[✓] Calibrated OPEN limit at Y={y_open}px (travel: {y_closed - y_open}px)", flush=True)

        client.publish(
            CALIBRATE_RESULT_TOPIC,
            json.dumps({"success": True, "action": "calibrate_open", "y_open": y_open}),
            qos=1,
        )
        wake_event.set()
    except Exception as err:
        print(f"[!] Error during open calibration: {err}", file=sys.stderr)
        client.publish(
            CALIBRATE_RESULT_TOPIC,
            json.dumps({"success": False, "error": str(err), "action": "calibrate_open"}),
            qos=1,
        )
