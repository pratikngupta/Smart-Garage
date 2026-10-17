#!/usr/bin/env python3
"""
Interactive & Command-Line Calibration Tool for Garage Camera Door Tracker.

Calibrates:
1. CLOSED position (y_closed) and horizontal tracking corridor.
2. OPEN position (y_open) and vertical travel distance.
3. Tag mounting panel ("middle", "top", "bottom").
4. Door frame ruler and overlay boundaries.

Saves directly to calibration.json which is hot-reloaded by detector.py in real-time.
"""

import argparse
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import cv2
import numpy as np

from detector import (
    _ARUCO_DETECTOR,
    ARUCO_TARGET_ID,
    detect_garage_status,
    load_calibration,
    save_calibration,
)
from snapshot import DEFAULT_WEBHOOK_URL, take_snapshot


def capture_frame(
    image_path: Optional[str] = None,
    webhook_url: str = DEFAULT_WEBHOOK_URL,
    timeout: int = 5,
) -> Tuple[np.ndarray, str]:
    """Retrieves an image from file or live camera."""
    if image_path:
        p = Path(image_path)
        if not p.exists():
            raise FileNotFoundError(f"Snapshot image not found: {image_path}")
        img = cv2.imread(str(p))
        if img is None:
            raise ValueError(f"Could not decode image file: {image_path}")
        return img, str(p)

    print(f"Capturing live snapshot from camera ({webhook_url})...")
    saved_path = take_snapshot(
        base_url=webhook_url,
        output_dir="snapshots",
        custom_filename="calibration_capture.jpg",
        timeout=timeout,
    )
    img = cv2.imread(str(saved_path))
    if img is None:
        raise ValueError("Could not decode captured live snapshot.")
    return img, str(saved_path)


def locate_marker(img: np.ndarray, target_id: int = ARUCO_TARGET_ID) -> Optional[Dict[str, Any]]:
    """Finds ArUco marker in the entire frame and computes center & bounding box."""
    if _ARUCO_DETECTOR is None:
        return None

    gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if len(img.shape) == 3 else img
    corners, ids, _ = _ARUCO_DETECTOR.detectMarkers(gray)

    if ids is not None and len(ids) > 0:
        for idx, mid in enumerate(ids.flatten()):
            if mid == target_id or target_id < 0:
                c = corners[idx][0]
                cx = float(np.mean(c[:, 0]))
                cy = float(np.mean(c[:, 1]))
                w = float(np.max(c[:, 0]) - np.min(c[:, 0]))
                h = float(np.max(c[:, 1]) - np.min(c[:, 1]))
                return {
                    "id": int(mid),
                    "center_x": int(round(cx)),
                    "center_y": int(round(cy)),
                    "width": int(round(w)),
                    "height": int(round(h)),
                    "corners": c,
                }
    return None


def show_status(image_path: Optional[str] = None, webhook_url: str = DEFAULT_WEBHOOK_URL):
    """Displays current calibration and live detection diagnostic report."""
    calib = load_calibration()
    img, src_name = capture_frame(image_path, webhook_url)
    h_img, w_img = img.shape[:2]

    marker = locate_marker(img)
    res = detect_garage_status(img, annotate=True, output_annotated_path="snapshots/calibration_status.jpg")

    print("\n" + "=" * 65)
    print("      GARAGE CAMERA VISION - CALIBRATION STATUS REPORT")
    print("=" * 65)
    print(f" Source Image      : {src_name} ({w_img}x{h_img} px)")
    print(f" Tag Mounting Panel: {calib.get('tag_panel', 'middle').upper()}")
    print("-" * 65)
    print(" [Stored Calibration]")
    print(f"   y_closed        : {calib.get('y_closed')} px")
    print(f"   y_open          : {calib.get('y_open')} px")
    print(f"   Travel Distance : {calib.get('y_closed', 0) - calib.get('y_open', 0)} px")
    print(f"   Corridor X      : {calib.get('corridor_x_min_ratio'):.2f} - {calib.get('corridor_x_max_ratio'):.2f} (approx {int(w_img*calib.get('corridor_x_min_ratio', 0.32))}px - {int(w_img*calib.get('corridor_x_max_ratio', 0.58))}px)")
    print(f"   Corridor Y      : {calib.get('corridor_y_min_ratio'):.2f} - {calib.get('corridor_y_max_ratio'):.2f}")
    print(f"   Door Frame Left : {calib.get('door_frame_left')} px | Right: {calib.get('door_frame_right')} px")
    print("-" * 65)
    print(" [Current Detection]")
    if marker:
        print(f"   ✓ Marker Found  : ArUco ID #{marker['id']}")
        print(f"   Position        : X={marker['center_x']} px, Y={marker['center_y']} px")
        print(f"   Tag Size        : {marker['width']}x{marker['height']} px")
    else:
        print("   ✗ Marker Not Found in frame (Door may be open or tag is obstructed)")

    print(f"   Door Status     : {res['status']}")
    print(f"   Open Percentage : {res['open_percent']}%")
    print(f"   Confidence      : {res['confidence']*100:.1f}%")
    print(f"   Inference Time  : {res['inference_ms']} ms")
    print(f"   Annotated Image : snapshots/calibration_status.jpg")
    print("=" * 65 + "\n")


def calibrate_closed(
    image_path: Optional[str] = None,
    webhook_url: str = DEFAULT_WEBHOOK_URL,
    panel: Optional[str] = None,
) -> Dict[str, Any]:
    """Captures CLOSED baseline and auto-tunes corridor bounds."""
    img, src_name = capture_frame(image_path, webhook_url)
    h_img, w_img = img.shape[:2]

    marker = locate_marker(img)
    if not marker:
        print("\n✗ ERROR: No ArUco marker ID 0 found in the image!", file=sys.stderr)
        print("Please ensure the printed tag is attached to the garage door and facing the camera.", file=sys.stderr)
        sys.exit(1)

    cx = marker["center_x"]
    cy = marker["center_y"]
    tag_w = marker["width"]

    # Calculate horizontal corridor centered around the tag with generous tolerance
    margin_px = max(250, int(tag_w * 4.0))
    x_min = max(0.05, round((cx - margin_px) / float(w_img), 3))
    x_max = min(0.95, round((cx + margin_px) / float(w_img), 3))

    # Calculate vertical corridor
    y_floor = min(h_img - 20, cy + int(tag_w * 1.5))
    y_max = min(0.98, round(y_floor / float(h_img), 3))

    door_left = max(50, cx - int(tag_w * 8.0))
    door_right = min(w_img - 50, cx + int(tag_w * 8.0))

    updates: Dict[str, Any] = {
        "reference_resolution": [w_img, h_img],
        "y_closed": cy,
        "corridor_x_min_ratio": x_min,
        "corridor_x_max_ratio": x_max,
        "corridor_y_max_ratio": y_max,
        "door_frame_left": door_left,
        "door_frame_right": door_right,
        "door_frame_floor": y_floor,
    }
    if panel:
        updates["tag_panel"] = panel

    new_calib = save_calibration(updates)
    print("\n✓ CLOSED Baseline Calibrated Successfully!")
    print(f"  Tag detected at : X={cx} px, Y={cy} px (size: {marker['width']}x{marker['height']} px)")
    print(f"  y_closed set to : {cy} px")
    print(f"  Corridor X      : {x_min:.3f} to {x_max:.3f} (center: {cx} px)")
    print(f"  Saved to        : calibration.json")
    return new_calib


def calibrate_open(
    image_path: Optional[str] = None,
    webhook_url: str = DEFAULT_WEBHOOK_URL,
    y_open_manual: Optional[int] = None,
) -> Dict[str, Any]:
    """Captures OPEN position or sets top travel limit."""
    calib = load_calibration()
    y_closed = calib.get("y_closed", 796)

    if y_open_manual is not None:
        y_open = y_open_manual
    else:
        img, src_name = capture_frame(image_path, webhook_url)
        marker = locate_marker(img)
        if marker:
            y_open = marker["center_y"]
            print(f"  Tag detected at OPEN position: X={marker['center_x']} px, Y={y_open} px")
        else:
            print("  Note: Tag is not visible in OPEN frame (e.g. tilted onto ceiling curve).")
            # Default to 550 px vertical travel or 220 px from top of frame
            y_open = max(180, int(y_closed - 550))
            print(f"  Setting recommended ceiling track limit: y_open = {y_open} px")

    travel = max(1, y_closed - y_open)
    y_min = max(0.05, round(y_open / 1296.0 - 0.05, 3))

    updates: Dict[str, Any] = {
        "y_open": y_open,
        "corridor_y_min_ratio": y_min,
        "door_frame_header": y_open,
    }

    new_calib = save_calibration(updates)
    print("\n✓ OPEN Position Calibrated Successfully!")
    print(f"  y_open set to   : {y_open} px")
    print(f"  Travel distance : {travel} px ({y_closed} px -> {y_open} px)")
    print(f"  Saved to        : calibration.json")
    return new_calib


def run_interactive_wizard(webhook_url: str = DEFAULT_WEBHOOK_URL):
    """Step-by-step interactive wizard."""
    print("\n" + "=" * 65)
    print("      SMART GARAGE CAMERA VISION - INTERACTIVE CALIBRATION")
    print("=" * 65)
    print(" This wizard will calibrate your door tracker for your new camera angle")
    print(" and tag placement.")
    print("\n MOUNTING RECOMMENDATION:")
    print(" • Recommended: Mount on PANEL 2 or PANEL 3 (Middle Section).")
    print("   Why? It sits comfortably above vehicle hoods and stays strictly")
    print("   vertical for 0-80% of travel, giving smooth real-time % tracking.")
    print(" • If mounted on PANEL 4 (Top Section), it curves into the ceiling")
    print("   within 15-20% of lifting, acting mainly as a Closed/Open sensor.")
    print("=" * 65 + "\n")

    panel = input("Which door section is your tag mounted on? [middle/top/bottom] (default: middle): ").strip().lower()
    if panel not in ["middle", "top", "bottom"]:
        panel = "middle"

    print(f"\nSelected Panel: {panel.upper()}")
    print("\n--- STEP 1: CALIBRATE CLOSED POSITION ---")
    print("1. Ensure your garage door is completely CLOSED.")
    print("2. Verify the printed ArUco marker is mounted flat on the door panel.")
    input("Press [Enter] when ready to capture CLOSED position...")

    try:
        calibrate_closed(webhook_url=webhook_url, panel=panel)
    except Exception as e:
        print(f"Error during closed calibration: {e}", file=sys.stderr)
        return

    print("\n--- STEP 2: CALIBRATE OPEN POSITION ---")
    print("1. Open your garage door completely (or lift it to maximum height).")
    input("Press [Enter] when ready to capture OPEN position...")

    try:
        calibrate_open(webhook_url=webhook_url)
    except Exception as e:
        print(f"Error during open calibration: {e}", file=sys.stderr)
        return

    print("\n--- STEP 3: VERIFICATION SCAN ---")
    show_status(webhook_url=webhook_url)
    print("Calibration complete! Your web dashboard and MQTT entities are now updated.")


def main():
    parser = argparse.ArgumentParser(description="Garage Camera Vision Calibration Tool.")
    parser.add_argument("--status", action="store_true", help="Display current calibration vs live camera view")
    parser.add_argument("--disable-status", action="store_true", help="Disable door status updates (dawn/maintenance override)")
    parser.add_argument("--enable-status", action="store_true", help="Re-enable door status updates")
    parser.add_argument("--wizard", action="store_true", help="Launch interactive step-by-step calibration wizard")
    parser.add_argument("--set-closed", action="store_true", help="Capture current camera snapshot and calibrate as CLOSED baseline")
    parser.add_argument("--set-open", action="store_true", help="Capture current camera snapshot and calibrate as OPEN position")
    parser.add_argument("--y-open", type=int, default=None, help="Manually set y_open coordinate (px)")
    parser.add_argument("--panel", choices=["middle", "top", "bottom"], default=None, help="Set mounting panel location")
    parser.add_argument("--image", default=None, help="Calibrate from image file instead of live camera")
    parser.add_argument("--url", default=DEFAULT_WEBHOOK_URL, help="Scrypted camera webhook URL")

    args = parser.parse_args()

    if args.disable_status:
        save_calibration({"status_disabled": True})
        print("✓ Door status tracking DISABLED. Saved to calibration.json.")
    elif args.enable_status:
        save_calibration({"status_disabled": False})
        print("✓ Door status tracking ENABLED. Saved to calibration.json.")
    elif args.set_closed:
        calibrate_closed(image_path=args.image, webhook_url=args.url, panel=args.panel)
    elif args.set_open or args.y_open is not None:
        calibrate_open(image_path=args.image, webhook_url=args.url, y_open_manual=args.y_open)
    elif args.status:
        show_status(image_path=args.image, webhook_url=args.url)
    elif args.wizard:
        run_interactive_wizard(webhook_url=args.url)
    else:
        # Default: show status and helpful options
        show_status(image_path=args.image, webhook_url=args.url)
        print("Tip: Run 'python calibrate.py --wizard' for step-by-step calibration.")
        print("     Run 'python calibrate.py --set-closed' to set current position as closed.")
        print("     Run 'python calibrate.py --set-open' to set current position as open.")
        print("     Run 'python calibrate.py --disable-status' to disable status (dawn override).\n")


if __name__ == "__main__":
    main()
